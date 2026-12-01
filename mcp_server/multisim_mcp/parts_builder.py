"""Declarative native .ms14 schematic builder and template extractor."""

from __future__ import annotations

import copy
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import xml.etree.ElementTree as ET

from multisim_mcp import component_placement, schematic_builder as sb
from multisim_mcp.ascii_paths import ascii_output_path
from multisim_mcp.ms14_ops import _export_spice_from_root
from multisim_mcp.multisim_client import Ms14Codec
from multisim_mcp.native_xml import parse_native_xml, write_native_xml
from multisim_mcp.schematic_beautifier import route_all_nets_clean


_ROTATION_MATRICES: dict[int, dict[str, str]] = {
    0: {"M00": "1.", "M01": "0.", "M10": "0.", "M11": "1."},
    90: {"M00": "0.", "M01": "1.", "M10": "-1.", "M11": "0."},
    180: {"M00": "-1.", "M01": "0.", "M10": "0.", "M11": "-1."},
    270: {"M00": "0.", "M01": "-1.", "M10": "1.", "M11": "0."},
}

KIND_ALIASES: dict[str, str] = {
    "res": "r",
    "resistor": "r",
    "cap": "c",
    "capacitor": "c",
    "ind": "l",
    "inductor": "l",
    "ground": "gnd",
    "ua741": "opamp741",
    "741": "opamp741",
    "u741": "opamp741",
    "lm741": "opamp741",
    "lm358": "lm324aj",
    "lm324": "lm324aj",
    "2n2222": "q2n2222a",
    "2n2222a": "q2n2222a",
    "2n3904": "q2n3904",
    "2n3906": "q2n3906",
    "npn": "qnpn",
    "pnp": "qpnp",
    "nmos": "mnmos",
    "pmos": "mpmos",
    "1n4148": "d1n4148",
    "1n4001": "d1n4001",
    "diode": "d",
    "1n4733a": "zener",
    "zener": "zener",
    "potentiometer": "pot",
    "vr": "pot",
    "scope": "scope_tk",
    "scope4": "scope_tk",
    "tek": "scope_tk",
    "xsc": "scope_tk",
    "scope2": "osc6",
    "osc": "osc6",
    "dmm": "xmm",
    "multimeter": "xmm",
    "fg": "xfg3",
    "funcgen": "xfg3",
    "vac": "v",
    "vsin": "v",
    "sin": "v",
    "pulse": "vpulse",
}


def template_search_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("MULTISIM_MCP_TEMPLATE_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        if p.is_dir():
            dirs.append(p)
    default_pack = Path(r"C:\MultisimMcp\component-pack")
    if default_pack.is_dir() and default_pack not in dirs:
        dirs.append(default_pack)
    builtin = Path(__file__).resolve().parent / "templates"
    if builtin.is_dir() and builtin not in dirs:
        dirs.append(builtin)
    return dirs


def _load_tmpl(name: str) -> ET.Element:
    for d in template_search_dirs():
        p = d / name
        if p.is_file():
            return copy.deepcopy(parse_native_xml(p).getroot())
    raise FileNotFoundError(f"Template file not found: {name}")


def _resolve_kind(kind: str) -> tuple[str, bool]:
    """Return (canonical_kind, is_zener_override)."""
    raw = kind.strip().lower()
    canonical = KIND_ALIASES.get(raw, raw)
    if canonical == "zener":
        # Prefer dedicated zener template if user extracted one, else d1n4148 + Zener card.
        for d in template_search_dirs():
            if (d / "zener_element.xml").is_file():
                return "zener", False
        return "d1n4148", True
    return canonical, False


def _port_files_for_kind(kind: str) -> list[Path]:
    seen_names: set[str] = set()
    files: list[Path] = []
    for d in template_search_dirs():
        if kind == "gnd" and (d / "gnd_port.xml").is_file() and "gnd_port.xml" not in seen_names:
            seen_names.add("gnd_port.xml")
            files.append(d / "gnd_port.xml")
        for fp in d.glob(f"{kind}_port*.xml"):
            if fp.name not in seen_names:
                seen_names.add(fp.name)
                files.append(fp)

    def _sort_key(fp: Path) -> tuple[int, str]:
        m = re.search(r"(\d+)", fp.stem)
        return (int(m.group(1)) if m else 0, fp.name)

    files.sort(key=_sort_key)
    return files


def _inspect_kind(kind: str) -> dict[str, Any]:
    elem_root = _load_tmpl(f"{kind}_element.xml")
    sym_root = _load_tmpl(f"sym_{kind}.xml")
    comp = elem_root.find("./CiComponent")
    sym = sym_root.find("./CIITSymbolComp")

    port_names: list[str] = []
    for pf in _port_files_for_kind(kind):
        proot = parse_native_xml(pf).getroot()
        pn = proot.find("./CiPort")
        if pn is not None:
            port_names.append((pn.get("LocalName") or "").removeprefix("&ASC"))

    pins: list[dict[str, Any]] = []
    if sym is not None:
        for pin in sym.iter("CIITPinSymbolComp"):
            conn = pin.find(".//CIITPinConnectorComp")
            pins.append(
                {
                    "name": (pin.get("PinName") or "").removeprefix("&ASC"),
                    "number": (pin.get("PinNumber") or "").removeprefix("&ASC"),
                    "x": int(float(conn.get("ptCenterX", "0"))) if conn is not None else 0,
                    "y": int(float(conn.get("ptCenterY", "0"))) if conn is not None else 0,
                }
            )

    has_model = False
    model_name: str | None = None
    for d in template_search_dirs():
        mf = d / f"{kind}_model.xml"
        if mf.is_file():
            has_model = True
            mroot = parse_native_xml(mf).getroot()
            mn = mroot.find("./CiModel")
            if mn is not None:
                model_name = (mn.get("LocalName") or "").removeprefix("&ASC")
            break

    has_instrument = any(
        (d / f"{kind}_instrument.xml").is_file() for d in template_search_dirs()
    )
    aliases = sorted(k for k, v in KIND_ALIASES.items() if v == kind)
    return {
        "kind": kind,
        "ports": port_names,
        "pins": pins,
        "has_model": has_model,
        "model_name": model_name,
        "has_instrument": has_instrument,
        "aliases": aliases,
    }


def list_part_templates() -> dict[str, Any]:
    """Discover all available native component templates and their exact pin names."""
    kinds: set[str] = set()
    for d in template_search_dirs():
        for sym in d.glob("sym_*.xml"):
            kind = sym.stem.removeprefix("sym_")
            if (d / f"{kind}_element.xml").is_file():
                kinds.add(kind)

    catalog: dict[str, Any] = {}
    for kind in sorted(kinds):
        try:
            catalog[kind] = _inspect_kind(kind)
        except Exception:
            continue
    return {
        "search_dirs": [str(d) for d in template_search_dirs()],
        "count": len(catalog),
        "templates": catalog,
        "virtual_kinds": {"zener": "Uses d1n4148 symbol + configurable zener_bv (default 5.1V)"},
        "aliases": KIND_ALIASES,
    }


def _write_clean_xml(path: Path, element: ET.Element) -> Path:
    for node in element.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None
    write_native_xml(ET.ElementTree(element), path)
    return path


def extract_component_template(
    source_path: str,
    refdes: str,
    kind: str,
    output_dir: str | None = None,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Extract a reusable component template from any .ms14 or decoded .xml file."""
    src = Path(source_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Source file not found: {src}")
    clean_kind = re.sub(r"[^A-Za-z0-9_]+", "_", kind.strip().lower()).strip("_")
    if not clean_kind:
        raise ValueError("kind must be a non-empty identifier")

    dest_dir = Path(
        output_dir or os.environ.get("MULTISIM_MCP_TEMPLATE_DIR") or r"C:\MultisimMcp\component-pack"
    ).expanduser().resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    active_codec = codec or Ms14Codec()
    if src.suffix.lower() == ".ms14":
        with tempfile.TemporaryDirectory(prefix="ms14_tmpl_") as tmp:
            xml_path = Path(tmp) / "source.xml"
            active_codec.decode(str(src), str(xml_path))
            root = parse_native_xml(xml_path).getroot()
    else:
        root = parse_native_xml(src).getroot()

    target_asc = sb._asc(refdes.strip())
    component_item: ET.Element | None = None
    component: ET.Element | None = None
    for item in root.iter("Item"):
        cand = item.find("./CiComponent")
        if cand is not None and (cand.get("LocalName") or "").upper() == target_asc.upper():
            component_item = item
            component = cand
            break
    if component_item is None or component is None:
        raise ValueError(f"Component {refdes!r} not found in {src}")

    comp_id = component_item.get("CiID")
    symbol_item = next(
        (
            item
            for item in root.iter("Item")
            if (s := item.find("./CIITSymbolComp")) is not None
            and s.get("CiComponent") == comp_id
        ),
        None,
    )
    if symbol_item is None:
        raise ValueError(f"No CIITSymbolComp linked to {refdes!r}")

    port_items = [
        item
        for item in root.iter("Item")
        if (p := item.find("./CiPort")) is not None and p.get("Component") == comp_id
    ]
    if not port_items:
        raise ValueError(f"No ports linked to {refdes!r}")

    def _port_key(item: ET.Element) -> tuple[int, str]:
        pname = (item.find("./CiPort").get("LocalName") or "").removeprefix("&ASC")
        m = re.search(r"\d+", pname)
        return (int(m.group()) if m else 1_000_000, pname)

    port_items.sort(key=_port_key)

    outputs: list[tuple[Path, ET.Element]] = [
        (dest_dir / f"{clean_kind}_element.xml", copy.deepcopy(component_item)),
        (dest_dir / f"sym_{clean_kind}.xml", copy.deepcopy(symbol_item)),
    ]
    for idx, pitem in enumerate(port_items, start=1):
        fname = (
            f"{clean_kind}_port.xml"
            if clean_kind == "gnd" and len(port_items) == 1
            else f"{clean_kind}_port{idx}.xml"
        )
        outputs.append((dest_dir / fname, copy.deepcopy(pitem)))

    model_id = component.get("Model")
    if model_id:
        model_item = next(
            (
                item
                for item in root.iter("Item")
                if item.get("CiID") == model_id and item.find("./CiModel") is not None
            ),
            None,
        )
        if model_item is not None:
            outputs.append((dest_dir / f"{clean_kind}_model.xml", copy.deepcopy(model_item)))

    marker = f"{refdes.strip().upper()}#"
    for node in root.iter("CSourceSymbolCollectNode"):
        if marker in (node.get("CompLongName") or "").upper():
            outputs.append((dest_dir / f"{clean_kind}_instrument.xml", copy.deepcopy(node)))
            break

    sym = outputs[1][1].find("./CIITSymbolComp")
    if sym is None:
        raise ValueError("Extracted symbol missing CIITSymbolComp")
    sym.set("Transformer-M00", "1.")
    sym.set("Transformer-M01", "0.")
    sym.set("Transformer-M10", "0.")
    sym.set("Transformer-M11", "1.")
    sym.set("Transformer-M20", "0.")
    sym.set("Transformer-M21", "0.")

    written = [str(_write_clean_xml(path, el)) for path, el in outputs]
    if hasattr(sb, "_TEMPLATE_CACHE") and isinstance(sb._TEMPLATE_CACHE, dict):
        sb._TEMPLATE_CACHE.clear()

    return {
        "kind": clean_kind,
        "source": str(src),
        "source_refdes": refdes,
        "output_dir": str(dest_dir),
        "written_files": written,
        "metadata": _inspect_kind(clean_kind),
    }


def _normalize_pin_nets(
    raw_pins: dict[str, str],
    valid_ports: list[str],
    kind: str,
    refdes: str,
) -> dict[str, str]:
    if kind == "gnd" and not raw_pins:
        return {valid_ports[0]: "0"}

    valid_upper = {p.upper(): p for p in valid_ports}
    aliases: dict[str, str] = {}
    if set(valid_ports) >= {"1", "2"} and len(valid_ports) == 2:
        aliases.update({"+": "1", "P": "1", "POS": "1", "-": "2", "N": "2", "NEG": "2"})
    if set(valid_ports) >= {"A", "K"}:
        aliases.update({"+": "A", "ANODE": "A", "P": "A", "-": "K", "C": "K", "CATHODE": "K"})
    if "1IN+" in valid_upper and "IN+" not in valid_upper:
        aliases.update({"IN+": "1IN+", "+": "1IN+", "IN-": "1IN-", "-": "1IN-", "OUT": "1OUT"})
    if "IN+" in valid_upper and "1IN+" not in valid_upper:
        aliases.update({"+": "IN+", "-": "IN-"})
    if "VS+" in valid_upper:
        aliases.update({"VCC": "VS+", "V+": "VS+", "VDD": "VS+"})
    if "VS-" in valid_upper:
        aliases.update({"VEE": "VS-", "V-": "VS-", "VSS": "VS-"})
    if kind == "scope_tk":
        aliases.update({"A": "1", "B": "2", "C": "3", "D": "4", "T": "5", "EXT": "5", "G": "7", "GND": "7"})
    if kind == "osc6":
        aliases.update({"A+": "1", "A-": "2", "B+": "3", "B-": "4", "EXT+": "5", "EXT-": "6"})

    resolved: dict[str, str] = {}
    for k, net in raw_pins.items():
        if net is None or str(net).strip() == "":
            continue
        ks = str(k).strip()
        if ks in valid_ports:
            target = ks
        elif ks.upper() in valid_upper:
            target = valid_upper[ks.upper()]
        elif ks.upper() in aliases and aliases[ks.upper()] in valid_ports:
            target = aliases[ks.upper()]
        elif kind == "gnd" and len(valid_ports) == 1:
            target = valid_ports[0]
        else:
            raise ValueError(
                f"Component {refdes} ({kind}) has unknown pin {ks!r}; valid pins: {valid_ports}"
            )
        resolved[target] = str(net).strip()
    return resolved


def _auto_place_parts(specs: list[dict[str, Any]]) -> None:
    """Assign clean 18px-grid coordinates to any parts lacking explicit (x, y)."""
    sources = []
    instruments = []
    gnds = []
    middle = []
    for sp in specs:
        if sp.get("x") is not None and sp.get("y") is not None:
            continue
        k = sp["canonical_kind"]
        if k in {"v", "vdc", "vpulse", "i", "xfg3"}:
            sources.append(sp)
        elif k in {"xmm", "scope_tk", "osc6"}:
            instruments.append(sp)
        elif k == "gnd":
            gnds.append(sp)
        else:
            middle.append(sp)

    def _snap(val: float) -> float:
        return float(round(val / 18.0) * 18)

    for idx, sp in enumerate(sources):
        sp["x"] = _snap(90)
        sp["y"] = _snap(162 + idx * 180)

    cols = max(2, min(4, math.ceil(math.sqrt(max(len(middle), 1)))))
    for idx, sp in enumerate(middle):
        col = idx % cols
        row = idx // cols
        sp["x"] = _snap(306 + col * 234)
        sp["y"] = _snap(180 + row * 198)

    right_x = _snap(306 + cols * 234 + 36)
    for idx, sp in enumerate(instruments):
        sp["x"] = right_x
        sp["y"] = _snap(180 + idx * 234)

    for idx, sp in enumerate(gnds):
        sp["x"] = _snap(90 + idx * 180)
        sp["y"] = _snap(648)


def _set_elem_symbol_text(sym_item: ET.Element, refdes: str, val_text: str | None) -> None:
    sym = sym_item.find("./CIITSymbolComp")
    if sym is None:
        return
    name_el = sym.find("./Objects/Item/CIITSymTextCompName")
    val_el = sym.find("./Objects/Item/CIITSymTextCompValue")
    if name_el is not None:
        name_el.set("Output", sb._asc(refdes))
    if val_el is not None and val_text is not None:
        val_el.set("Output", sb._asc(val_text))


def build_schematic_from_parts(
    parts: list[dict[str, Any]],
    output_ms14: str,
    sheet_size: list[float] | None = None,
    auto_gnd: bool = True,
    render_image: str | None = None,
    open_in_multisim: bool = False,
    verify_spice: bool = True,
    overwrite: bool = True,
    client: Any = None,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Build a native editable Multisim .ms14 schematic from a declarative part list.

    Each item in ``parts`` supports:
      - ``refdes`` (str): e.g. ``"R1"``, ``"U1"``, ``"XSC1"``
      - ``kind`` (str): template kind or alias (``"r"``, ``"c"``, ``"vdc"``,
        ``"v"``, ``"vpulse"``, ``"pot"``, ``"opamp741"``, ``"lm324aj"``,
        ``"lm393"``, ``"q2n2222a"``, ``"q2n3904"``, ``"q2n3906"``, ``"d1n4148"``,
        ``"d1n4001"``, ``"zener"``, ``"xmm"``, ``"scope_tk"``, etc.)
      - ``pins`` (dict[str, str]): pin-name -> net-name mapping
      - ``value`` (str | float, optional): R/C/L/VDC/POT value
      - ``pot_pct`` (float, optional): wiper percentage 0..100 for ``pot``
      - ``zener_bv`` (float, optional): breakdown voltage for ``zener`` (default 5.1)
      - ``ac_vpk``, ``ac_freq``, ``ac_offset``, ``ac_mag``, ``ac_phase`` (optional for ``v``)
      - ``pulse_v1``, ``pulse_v2``, ``pulse_td``, ``pulse_tr``, ``pulse_tf``, ``pulse_pw``, ``pulse_per`` (optional for ``vpulse``)
      - ``label`` (str, optional): visible value text override
      - ``x``, ``y`` (float, optional): sheet coordinates (auto-placed if omitted)
      - ``rotation`` (int, optional): 0, 90, 180, or 270
    """
    t0 = time.perf_counter()
    if not parts:
        raise ValueError("parts list must not be empty")

    out_path = Path(output_ms14).expanduser().resolve()
    if out_path.suffix.lower() != ".ms14":
        raise ValueError("output_ms14 must end with .ms14")
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    img_path = Path(render_image).expanduser().resolve() if render_image else None
    if img_path is not None and img_path.exists() and not overwrite:
        raise FileExistsError(f"Image already exists: {img_path}")

    # 1. Validate & normalize all part specs before touching XML.
    specs: list[dict[str, Any]] = []
    seen_refdes: set[str] = set()
    has_explicit_gnd = False
    for raw in parts:
        refdes = str(raw["refdes"]).strip()
        if not refdes:
            raise ValueError("Every part must have a non-empty refdes")
        if refdes.upper() in seen_refdes:
            raise ValueError(f"Duplicate refdes: {refdes}")
        seen_refdes.add(refdes.upper())

        canonical_kind, is_zener = _resolve_kind(str(raw["kind"]))
        if canonical_kind == "gnd":
            has_explicit_gnd = True
        port_files = _port_files_for_kind(canonical_kind)
        if not port_files:
            raise FileNotFoundError(f"No port templates found for kind {canonical_kind!r}")
        valid_ports = [
            (parse_native_xml(pf).getroot().find("./CiPort").get("LocalName") or "").removeprefix("&ASC")
            for pf in port_files
        ]
        pin_nets = _normalize_pin_nets(
            dict(raw.get("pins") or {}), valid_ports, canonical_kind, refdes
        )
        rot = int(raw.get("rotation", 0)) % 360
        if rot not in _ROTATION_MATRICES:
            raise ValueError(f"{refdes}: rotation must be 0, 90, 180, or 270 (got {rot})")

        specs.append(
            {
                **raw,
                "refdes": refdes,
                "canonical_kind": canonical_kind,
                "is_zener": is_zener,
                "pin_nets": pin_nets,
                "rotation": rot,
            }
        )

    _auto_place_parts(specs)

    # Auto-insert clustered local GND symbols when net "0" is used without explicit GND.
    if auto_gnd and not has_explicit_gnd:
        gnd_buckets: dict[int, list[float]] = {}
        for sp in specs:
            if "0" in sp["pin_nets"].values():
                bucket = int(float(sp["x"]) // 360)
                gnd_buckets.setdefault(bucket, []).append(float(sp["y"]))
        if gnd_buckets:
            for idx, (bucket, ys) in enumerate(sorted(gnd_buckets.items()), start=1):
                gnd_ref = "0" if idx == 1 and "0" not in seen_refdes else f"GND{idx}"
                gx = float(round(((bucket * 360) + 126) / 18.0) * 18)
                gy = float(round((max(ys) + 144) / 18.0) * 18)
                specs.append(
                    {
                        "refdes": gnd_ref,
                        "kind": "gnd",
                        "canonical_kind": "gnd",
                        "is_zener": False,
                        "pin_nets": {"1": "0"},
                        "rotation": 0,
                        "x": gx,
                        "y": gy,
                    }
                )

    # Compute sheet bounds dynamically so nothing ever clips.
    max_x = max(float(sp["x"]) for sp in specs) + 324.0
    max_y = max(float(sp["y"]) for sp in specs) + 270.0
    if sheet_size and len(sheet_size) == 2:
        sheet_w_in = max(float(sheet_size[0]), max_x / 96.0)
        sheet_h_in = max(float(sheet_size[1]), max_y / 96.0)
    else:
        sheet_w_in = max(14.0, math.ceil(max_x / 96.0))
        sheet_h_in = max(10.0, math.ceil(max_y / 96.0))

    # 2. Assemble native Multisim XML.
    root = _load_tmpl("minimal.ms14.xml")
    for element in root.iter():
        if "User" in element.attrib:
            element.set("User", sb._asc("multisim-mcp"))
        if "OwnerName" in element.attrib:
            element.set("OwnerName", sb._asc("multisim-mcp"))

    _diagram, composite, elements, circuit_item = sb._find_main_diagram(root)
    objects = composite.find("./Objects")
    refs = composite.find("./ReferencedComponents")
    circuit = circuit_item.find("./CiCircuit")
    models_el = next(root.iter("Models"), None)

    sb._clear(objects)
    sb._clear(refs)
    for child in list(elements):
        if child is not circuit_item:
            elements.remove(child)
    elements.remove(circuit_item)
    sb._clear(circuit.find("./Nodes"))
    sb._clear(circuit.find("./Components"))

    ids = sb.IdAllocator()
    sb._remap_subtree(circuit_item, ids)
    circuit_id = circuit_item.get("CiID")
    circuit_name = (circuit_item.get("LocalName") or "minimal").removeprefix("&ASC")

    instruments_data = sb._find_by_tag(root, "InstrumentsData")
    if instruments_data is not None:
        sb._clear(instruments_data)

    sheet_w_px = sheet_w_in * 96.0
    sheet_h_px = sheet_h_in * 96.0
    for tag in root.iter("DesignSheet"):
        tag.set("Width", f"{sheet_w_px:g}")
        tag.set("Height", f"{sheet_h_px:g}")
    for tag in root.iter("WorkArea"):
        tag.set("Right", f"{sheet_w_px:g}")
        tag.set("Bottom", f"{sheet_h_px:g}")

    node_records: dict[str, dict[str, Any]] = {}
    connections: dict[str, list[dict[str, Any]]] = {}
    component_items: list[ET.Element] = []
    port_items: list[ET.Element] = []
    model_refs: set[str] = set()
    embedded_models: dict[str, ET.Element] = {}
    placement_boxes: list[dict[str, Any]] = []

    def get_node(net_name: str) -> dict[str, Any]:
        if net_name not in node_records:
            tmpl = "node_v0.xml" if net_name == "0" else "node_named.xml"
            nitem = _load_tmpl(tmpl)
            sb._remap_subtree(nitem, ids)
            n = nitem.find("./CiNode")
            n.set("LocalName", sb._asc(net_name))
            sb._clear(n.find("./Ports"))
            node_records[net_name] = {"item": nitem, "ports": n.find("./Ports")}
        return node_records[net_name]

    def attach_model(
        key: str,
        model_file: str,
        custom_name: str | None = None,
        custom_card: str | None = None,
    ) -> str:
        if key not in embedded_models:
            mitem = _load_tmpl(model_file)
            sb._remap_subtree(mitem, ids)
            m = mitem.find("./CiModel")
            m.set("Scope", circuit_id)
            if custom_name:
                m.set("LocalName", sb._asc(custom_name))
            if custom_card:
                cs = m.find(".//CiaCString")
                if cs is not None:
                    cs.set("String", sb._asc(custom_card))
            embedded_models[key] = mitem
            model_refs.add(mitem.get("CiID"))
        return embedded_models[key].get("CiID")

    for sp in specs:
        kind = sp["canonical_kind"]
        refdes = sp["refdes"]
        elem_item = _load_tmpl(f"{kind}_element.xml")
        sym_item = _load_tmpl(f"sym_{kind}.xml")

        orig_port_order = [
            el.get("CiID")
            for el in elem_item.findall("./CiComponent/Ports/Item")
            if el.get("CiID")
        ]
        loaded_ports = [
            copy.deepcopy(parse_native_xml(fp).getroot())
            for fp in _port_files_for_kind(kind)
        ]
        by_orig_id = {pt.get("CiID"): pt for pt in loaded_ports if pt.get("CiID")}
        if orig_port_order and all(pid in by_orig_id for pid in orig_port_order):
            port_tmpls = [by_orig_id[pid] for pid in orig_port_order]
        else:
            port_tmpls = loaded_ports

        sb._remap_subtree(elem_item, ids)
        sb._remap_subtree(sym_item, ids)
        comp = elem_item.find("./CiComponent")
        sym = sym_item.find("./CIITSymbolComp")
        comp.set("Circuit", circuit_id)
        comp.set("LocalName", sb._asc(refdes))
        comp.set("SymCompID", sym_item.get("ID"))
        sym.set("CiComponent", elem_item.get("CiID"))

        # Generic model & instrument attachment for ANY extracted template.
        if not sp["is_zener"]:
            for d in template_search_dirs():
                if (d / f"{kind}_model.xml").is_file():
                    mid = attach_model(kind, f"{kind}_model.xml")
                    comp.set("Model", mid)
                    break
            for d in template_search_dirs():
                if (d / f"{kind}_instrument.xml").is_file():
                    inst = _load_tmpl(f"{kind}_instrument.xml")
                    inst.set("CompLongName", sb._asc(f"{refdes}#1/{circuit_name}:"))
                    if instruments_data is not None:
                        instruments_data.append(inst)
                    break

        # Parameter injection per kind.
        label_override = sp.get("label")
        pl = comp.find(".//CiaParamList")
        doubles = pl.findall("./doubles/Item") if pl is not None else []
        params = pl.findall("./parameters/Item") if pl is not None else []

        if kind in {"r", "c", "l"}:
            val_raw = sp.get("value")
            if val_raw is not None:
                num, disp = sb.parse_spice_value(str(val_raw))
                sb._set_component_value(elem_item, kind.upper(), disp, num, [])
            else:
                disp = (params[1].get("Value") or "").removeprefix("&ASC") if len(params) > 1 else ""
            if kind == "r":
                comp.find(".//CiaSpiceTmpltExprt").set("String", sb._asc("r%p %t1 %t2 #1"))
            unit_suffix = "F" if kind == "c" else ("H" if kind == "l" else "")
            _set_elem_symbol_text(sym_item, refdes, label_override or f"{disp}{unit_suffix}")

        elif kind == "vdc":
            val_raw = sp.get("value", "12")
            num, disp = sb.parse_spice_value(str(val_raw))
            if len(doubles) > 1:
                doubles[1].set("Value", format(num, ".17g"))
            if len(params) > 1:
                params[1].set("Value", sb._asc(disp))
            _set_elem_symbol_text(sym_item, refdes, label_override or f"{disp}V")

        elif kind == "v":
            vpk_num, vpk_disp = sb.parse_spice_value(str(sp.get("ac_vpk", sp.get("value", "1"))))
            off_num, off_disp = sb.parse_spice_value(str(sp.get("ac_offset", "0")))
            freq_num, freq_disp = sb.parse_spice_value(str(sp.get("ac_freq", "1k")))
            ac_num, ac_disp = sb.parse_spice_value(str(sp.get("ac_mag", vpk_disp)))
            ph_num, ph_disp = sb.parse_spice_value(str(sp.get("ac_phase", "0")))
            for idx, (n, d) in (
                (1, (vpk_num, vpk_disp)),
                (3, (off_num, off_disp)),
                (5, (freq_num, freq_disp)),
                (13, (ac_num, ac_disp)),
                (15, (ph_num, ph_disp)),
            ):
                if idx < len(doubles):
                    doubles[idx].set("Value", format(n, ".17g"))
                if idx < len(params):
                    params[idx].set("Value", sb._asc(d))
            _set_elem_symbol_text(sym_item, refdes, label_override or f"{vpk_disp}Vpk\n{freq_disp}Hz")

        elif kind == "vpulse":
            defaults = {
                1: ("pulse_v1", "0"),
                3: ("pulse_v2", "5"),
                5: ("pulse_td", "0"),
                7: ("pulse_tr", "1n"),
                9: ("pulse_tf", "1n"),
                11: ("pulse_pw", "0.5m"),
                13: ("pulse_per", "1m"),
                15: ("ac_mag", "1"),
            }
            for idx, (key, dflt) in defaults.items():
                n, d = sb.parse_spice_value(str(sp.get(key, dflt)))
                if idx < len(doubles):
                    doubles[idx].set("Value", format(n, ".17g"))
                if idx < len(params):
                    params[idx].set("Value", sb._asc(d))
            _set_elem_symbol_text(sym_item, refdes, label_override or "PULSE")

        elif kind == "pot":
            total_r, disp_r = sb.parse_spice_value(str(sp.get("value", "10k")))
            pct = max(0.0, min(100.0, float(sp.get("pot_pct", 50.0))))
            factor = max(1e-7, min(0.9999999, pct / 100.0))
            r12 = factor * total_r
            r23 = (1.0 - factor) * total_r
            if len(doubles) > 5:
                doubles[3].set("Value", "5.")
                params[3].set("Value", sb._asc("5"))
                doubles[5].set("Value", format(total_r, ".17g"))
                params[5].set("Value", sb._asc(disp_r))
            tmpl_str = (comp.find(".//CiaSpiceTmpltExprt").get("String") or "").removeprefix("&ASC")
            tmpl_str = re.sub(
                r"(?m)^\*\s+[\d.]+\s+VARIABLE\s+setting\b",
                f"*  {pct:<15.1f} VARIABLE  setting",
                tmpl_str,
            )
            tmpl_str = re.sub(
                r"(?ms)\.subckt Potentiometer%p 1 2 3.*?\.ends",
                f".subckt Potentiometer%p 1 2 3\nR1 1 2  {r12:.6g}\nR2 2 3  {r23:.6g}\n.ends",
                tmpl_str,
            )
            comp.find(".//CiaSpiceTmpltExprt").set("String", sb._asc(tmpl_str))
            for cs in comp.findall(".//CiaCollString"):
                items = cs.findall("./strings/Item")
                if len(items) >= 16 and "BEGIN-INTERACT" in (items[5].get("Value") or ""):
                    items[5].set("Value", sb._asc(tmpl_str))
                    items[15].set("Value", sb._asc(f"0.000000;{pct:.6f};"))
            for txt in sym.iter("CIITVariableSymText"):
                txt.set("Output", sb._asc(f"{pct:.0f} %"))
            sym.set("OrientationFlip", "0")
            _set_elem_symbol_text(sym_item, refdes, label_override or f"{disp_r}\nKey=A")

        elif sp["is_zener"]:
            bv = float(sp.get("zener_bv", 5.1))
            zname = f"ZENER_{str(bv).replace('.', '_')}V"
            zcard = (
                f".MODEL {zname} D (\n"
                f"+ IS=7.03E-16 RS=0.85 N=1.0 BV={bv:g} IBV=0.049\n"
                "+ CJO=1.10E-10 VJ=0.75 M=0.33 TT=5.0E-8 EG=1.11 XTI=3)"
            )
            mid = attach_model(zname, "d1n4148_model.xml", zname, zcard)
            comp.set("Model", mid)
            for cs in comp.findall(".//CiaCollString"):
                items = cs.findall("./strings/Item")
                if len(items) >= 6 and ".MODEL" in (items[5].get("Value") or "").upper():
                    items[0].set("Value", sb._asc("ZENER"))
                    items[1].set("Value", sb._asc(f"{bv:g}V"))
                    items[2].set("Value", sb._asc("ZENER"))
                    items[3].set("Value", sb._asc(f"{bv:g}V"))
                    items[5].set("Value", sb._asc(zcard))
            _set_elem_symbol_text(sym_item, refdes, label_override or f"Zener {bv:g}V")

        elif kind == "opamp5":
            comp.find(".//CiaSpiceTmpltExprt").set(
                "String", sb._asc("e%p %tOUT 0 %tIN+ %tIN- 1e5")
            )
            _set_elem_symbol_text(sym_item, refdes, label_override or "OPAMP5")

        elif kind in {"xmm", "scope_tk", "osc6", "xfg3", "gnd"}:
            _set_elem_symbol_text(sym_item, refdes, label_override)

        else:
            default_lbl = label_override or (
                str(sp["value"]) if sp.get("value") is not None else None
            )
            _set_elem_symbol_text(sym_item, refdes, default_lbl)

        if comp.get("Model"):
            model_refs.add(comp.get("Model"))

        # Row-vector placement & upright rotated labels.
        rot_deg = sp["rotation"]
        rot = _ROTATION_MATRICES[rot_deg]
        a, b = float(rot["M00"]), float(rot["M01"])
        c, d = float(rot["M10"]), float(rot["M11"])
        px0, py0 = float(sp["x"]), float(sp["y"])
        rect = sym.find(".//CIITSymbolBorderRect")
        if rot_deg != 0 and rect is not None:
            from multisim_mcp.schematic_beautifier import _symbol_visual_center_local

            cx, cy = _symbol_visual_center_local(sym)
            tx = px0 + cx - (cx * a + cy * c)
            ty = py0 + cy - (cx * b + cy * d)
            for tag, off_y in (("CIITSymTextCompName", -12), ("CIITSymTextCompValue", 12)):
                lbl = sym.find(f"./Objects/Item/{tag}")
                if lbl is not None:
                    dx_s = -16.0 if rot_deg == 180 else 22.0
                    dy_s = (-28.0 if tag == "CIITSymTextCompName" else 20.0) if rot_deg == 180 else float(off_y)
                    lx = cx + dx_s * a + dy_s * b
                    ly = cy + dx_s * c + dy_s * d
                    lbl.set("Transformer-M00", f"{a:g}")
                    lbl.set("Transformer-M01", f"{c:g}")
                    lbl.set("Transformer-M10", f"{b:g}")
                    lbl.set("Transformer-M11", f"{d:g}")
                    lbl.set("Transformer-M20", f"{lx:g}")
                    lbl.set("Transformer-M21", f"{ly:g}")
                    lbl.set("HorizontalAlign", "0")
        else:
            tx, ty = px0, py0
        for k, v in rot.items():
            sym.set(f"Transformer-{k}", v)
        sym.set("Transformer-M20", f"{tx:g}")
        sym.set("Transformer-M21", f"{ty:g}")

        # Ports & pin coordinates.
        comp_ports = comp.find("./Ports")
        if comp_ports is None:
            comp_ports = ET.SubElement(comp, "Ports")
        else:
            sb._clear(comp_ports)

        port_by_name: dict[str, ET.Element] = {}
        for pt in port_tmpls:
            sb._remap_subtree(pt, ids)
            pn = pt.find("./CiPort")
            pn.set("Component", elem_item.get("CiID"))
            pname = (pn.get("LocalName") or "").removeprefix("&ASC")
            port_by_name[pname] = pt
            comp_ports.append(ET.Element("Item", {"CiID": pt.get("CiID")}))
            port_items.append(pt)

        pin_by_port_id: dict[str, tuple[str, float, float]] = {}
        hull_pts: list[tuple[float, float]] = []
        from multisim_mcp.schematic_beautifier import _xform_point

        for pin in sym.iter("CIITPinSymbolComp"):
            pname = (pin.get("PinName") or "").removeprefix("&ASC")
            if kind == "gnd":
                pt_item = next(iter(port_by_name.values()))
                pname = (pt_item.find("./CiPort").get("LocalName") or "").removeprefix("&ASC")
            elif pname not in port_by_name:
                continue
            else:
                pt_item = port_by_name[pname]
            pin.set("PortID", pt_item.get("CiID"))
            conn_item = pin.find(".//Item[@Class='CIITPinConnectorComp']")
            conn = conn_item.find("./CIITPinConnectorComp")
            lx = float(conn.get("ptCenterX", "0"))
            ly = float(conn.get("ptCenterY", "0"))
            ix, iy = _xform_point(pin, lx, ly)
            gx_f, gy_f = _xform_point(sym, ix, iy)
            gx, gy = round(gx_f), round(gy_f)
            pin_by_port_id[pname] = (conn_item.get("ID"), gx, gy)
            hull_pts.append((gx, gy))

        if hull_pts:
            xs = [pt[0] for pt in hull_pts]
            ys = [pt[1] for pt in hull_pts]
            placement_boxes.append(
                {
                    "refdes": refdes,
                    "x": min(xs) - 12,
                    "y": min(ys) - 12,
                    "width": max(xs) - min(xs) + 24,
                    "height": max(ys) - min(ys) + 24,
                }
            )

        for pname, pt_item in port_by_name.items():
            net_name = sp["pin_nets"].get(pname)
            if not net_name and kind == "gnd":
                net_name = "0"
            pn = pt_item.find("./CiPort")
            pn_nodes = pn.find("./Nodes")
            if pn_nodes is not None:
                sb._clear(pn_nodes)
            if not net_name:
                if "Net" in pn.attrib:
                    del pn.attrib["Net"]
                continue
            nrec = get_node(net_name)
            pn.set("Net", nrec["item"].get("CiID"))
            if pn_nodes is None:
                pn_nodes = ET.SubElement(pn, "Nodes")
            pn_nodes.append(ET.Element("Item", {"CiID": nrec["item"].get("CiID")}))
            nrec["ports"].append(ET.Element("Item", {"CiID": pt_item.get("CiID")}))
            conn_id, gx, gy = pin_by_port_id[pname]
            connections.setdefault(net_name, []).append(
                {
                    "refdes": refdes,
                    "port_name": pname,
                    "x": gx,
                    "y": gy,
                    "symbol": sym_item,
                    "connector_id": conn_id,
                }
            )

        objects.append(sym_item)
        component_items.append(elem_item)

    nodes_el = circuit.find("./Nodes")
    comps_el = circuit.find("./Components")
    for nrec in node_records.values():
        nodes_el.append(ET.Element("Item", {"CiID": nrec["item"].get("CiID")}))
        elements.append(nrec["item"])
    for citem in component_items:
        comps_el.append(ET.Element("Item", {"CiID": citem.get("CiID")}))
        elements.append(citem)
    for pitem in port_items:
        elements.append(pitem)
    for mitem in embedded_models.values():
        elements.append(mitem)
    elements.append(circuit_item)

    if models_el is not None:
        sb._clear(models_el)
        for mid in sorted(model_refs):
            ET.SubElement(models_el, "Item", {"CiID": mid})
    ref_models = next(root.iter("ReferencedModels"), None)
    if ref_models is not None:
        sb._clear(ref_models)
        for mid in sorted(model_refs):
            ref_models.append(ET.Element("Item", {"CiID": mid}))

    # 3. Route power rails, local GND drops, and MST signal nets cleanly.
    route_all_nets_clean(root, ids, load_tmpl=_load_tmpl)

    for node in root.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None

    # 4. Encode .ms14 (ASCII-safe) and run structural + SPICE checks.
    active_codec = codec or Ms14Codec()
    with ascii_output_path(out_path) as safe_ms14:
        xml_path = Path(str(safe_ms14) + ".xml")
        write_native_xml(ET.ElementTree(root), xml_path)
        active_codec.encode(str(xml_path), str(safe_ms14))
        component_placement.set_sheet_size(
            safe_ms14, sheet_w_in, sheet_h_in, output_ms14=safe_ms14, overwrite=True, codec=active_codec
        )
        # Re-check overlap on the final encoded XML.
        final_xml = Path(tmp_xml) if (tmp_xml := str(safe_ms14) + ".final.xml") else xml_path
        active_codec.decode(str(safe_ms14), str(final_xml))
        final_root = parse_native_xml(final_xml).getroot()
        if final_xml.is_file():
            final_xml.unlink(missing_ok=True)
        if xml_path.is_file():
            xml_path.unlink(missing_ok=True)

    dangling = [
        {"net": net, "pin": f"{plist[0]['refdes']}.{plist[0]['port_name']}"}
        for net, plist in connections.items()
        if len(plist) == 1
    ]
    spice_check = (
        _export_spice_from_root(final_root, title=out_path.stem, include_instruments=False)
        if verify_spice
        else None
    )

    # Overlap check using fixed component_placement.collect_placement
    final_place = component_placement.collect_placement(final_root)
    boxes = [rec["box"] for rec in final_place.values() if "width" in rec["box"]]
    overlaps: list[tuple[str, str]] = []
    for i in range(len(boxes)):
        b1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            b2 = boxes[j]
            if (
                b1["x"] < b2["x"] + b2["width"]
                and b1["x"] + b1["width"] > b2["x"]
                and b1["y"] < b2["y"] + b2["height"]
                and b1["y"] + b1["height"] > b2["y"]
            ):
                overlaps.append((b1["refdes"], b2["refdes"]))

    if img_path is not None or open_in_multisim:
        if client is None:
            raise RuntimeError("Multisim COM client is required for render_image / open_in_multisim")
        client.open_circuit(str(out_path))
        if img_path is not None:
            client.get_circuit_image(str(img_path), 0)

    elapsed = round(time.perf_counter() - t0, 3)
    return {
        "success": True,
        "ms14": str(out_path),
        "image": str(img_path) if img_path else None,
        "sheet_size_in": [sheet_w_in, sheet_h_in],
        "component_count": len(component_items),
        "net_count": len(node_records),
        "grounded": "0" in node_records,
        "dangling_single_pin_nets": dangling,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "spice_warnings": spice_check["warnings"] if spice_check else [],
        "spice_preview": spice_check["netlist"] if spice_check else None,
        "elapsed_sec": elapsed,
    }
