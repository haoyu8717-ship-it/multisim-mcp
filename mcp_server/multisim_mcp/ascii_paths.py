"""Transparent ASCII staging helpers for Multisim COM and codec paths.

NI Multisim 14.3 COM APIs and the ewd/ewe codecs can fail when file paths
contain non-ASCII characters (for example, Chinese Windows user profiles such
as ``C:\\Users\\<YourName>\\...``).  These helpers transparently stage non-ASCII
inputs and outputs through an ASCII directory under ``MULTISIM_MCP_WORKDIR``
and copy results back to the caller's real destination.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import time
from typing import Iterator
import uuid


_NON_ALNUM_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")


def is_ascii_path(path: str | Path) -> bool:
    """Return True if the resolved string form of ``path`` is pure ASCII."""
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def staging_root() -> Path:
    """Return the ASCII staging root directory."""
    base = os.environ.get("MULTISIM_MCP_WORKDIR") or r"C:\MultisimMcp\work"
    root = Path(base).expanduser()
    if not is_ascii_path(root):
        root = Path(r"C:\MultisimMcp\work")
    bridge = root / ".ascii_bridge"
    bridge.mkdir(parents=True, exist_ok=True)
    return bridge


def safe_ascii_filename(path: Path) -> str:
    """Return an ASCII-safe filename preserving the original suffix."""
    suffix = "".join(path.suffixes)
    stem = path.name[: len(path.name) - len(suffix)] if suffix else path.name
    ascii_stem = _NON_ALNUM_ASCII_RE.sub("_", stem).strip("._-")
    if not ascii_stem:
        ascii_stem = "design"
    ascii_suffix = _NON_ALNUM_ASCII_RE.sub("", suffix)
    return f"{ascii_stem}{ascii_suffix}"


def cleanup_stale_staging(max_age_hours: float = 24.0) -> int:
    """Best-effort cleanup of old staging subdirectories."""
    removed = 0
    try:
        root = staging_root()
        cutoff = time.time() - max_age_hours * 3600.0
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    except Exception:
        pass
    return removed


@contextmanager
def ascii_input_path(path: str | Path) -> Iterator[Path]:
    """Yield an ASCII path for reading an existing file.

    If ``path`` is already pure ASCII, yields the resolved path directly
    without copying. Otherwise stages a copy into an ASCII temp directory and
    cleans up the staging folder on exit.
    """
    real_path = Path(path).expanduser().resolve()
    if is_ascii_path(real_path):
        yield real_path
        return

    cleanup_stale_staging()
    stage_dir = staging_root() / f"in_{uuid.uuid4().hex[:12]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_dir / safe_ascii_filename(real_path)
    try:
        if real_path.is_file():
            shutil.copy2(real_path, staged)
        yield staged
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


@contextmanager
def ascii_output_path(
    path: str | Path,
    copy_if_exists: bool = False,
) -> Iterator[Path]:
    """Yield an ASCII path for writing an output file, then sync back.

    If ``path`` is already pure ASCII, ensures its parent directory exists and
    yields the resolved path directly. Otherwise stages in an ASCII directory,
    copies any created file back to ``path`` on normal exit, and cleans up.
    """
    real_path = Path(path).expanduser().resolve()
    real_path.parent.mkdir(parents=True, exist_ok=True)
    if is_ascii_path(real_path):
        yield real_path
        return

    cleanup_stale_staging()
    stage_dir = staging_root() / f"out_{uuid.uuid4().hex[:12]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_dir / safe_ascii_filename(real_path)
    try:
        if copy_if_exists and real_path.is_file():
            shutil.copy2(real_path, staged)
        yield staged
        if staged.is_file():
            shutil.copy2(staged, real_path)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
