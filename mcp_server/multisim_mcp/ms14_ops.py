"""Offline .ms14 inspection, parameter editing, SPICE export, and fast ngspice simulation."""

from __future__ import annotations

import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

from multisim_mcp.multisim_client import Ms14Codec
from multisim_mcp.native_xml import parse_native_xml, write_native_xml
from multisim_mcp.ngspice_backend import resolve_ngspice_executable
from multisim_mcp.preferred_values import parse_spice_scalar
from multisim_mcp.schematic_builder import _asc, parse_spice_value


_INSTRUMENT_PREFIXES = ("XSC", "XMM", "XFG", "OSC")
_SAFE_SPICE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _strip_asc(value: str | None) -> str:
    text = value or ""
    return text[4:] if text.startswith("&ASC") else text


def _sanitize_ewb_spice_units(text: str) -> str:
    """Strip EWB/Multisim physical unit suffixes that break ngspice (e.g. 1.5e-5A -> 1.5e-5)."""
    out_lines: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("*"):
            out_lines.append(line)
            continue
        # 1. Explicit word units after numbers or metric prefixes (100Kohm -> 100K)
        line = re.sub(
            r"(?i)(?<=\d)(meg|[fpnumkgt])?(ohms?|hz|volts?|amps?|farads?|henrys?|sec)\b",
            lambda m: m.group(1) or "",
            line,
        )
        # 2. Single-letter physical units after scientific notation (1.516e-005A -> 1.516e-005)
        line = re.sub(r"(?i)(\b\d+(?:\.\d+)?e[+-]?\d+)[AVFHs]\b", r"\1", line)
        # 3. Single-letter physical units after metric prefixes (750mV -> 750m)
        line = re.sub(r"(?i)(\b\d+(?:\.\d+)?(?:meg|[pnumkgt]))[AVFHs]\b", r"\1", line)
        # 4. Trailing A/V on DC sources (DC 1.68573V -> DC 1.68573)
        line = re.sub(
            r"(?i)(\bDC\s+[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?)[AV]\b",
            r"\1",
            line,
        )
        # 5. Trailing A/V/F/H/s on explicit zero model parameters (Cjo=0F -> Cjo=0, Tt=0s -> Tt=0)
        line = re.sub(
            r"(?i)(\b(?:Is|Ibv|Ikf|Ikr|Ise|Isc|Cjo|Cjs|Cje|Cjc|Tt|Tf|Tr|Vj|Vje|Vjc|Vb|Bv)\s*=\s*0(?:\.0+)?)[AVFHs]\b",
            r"\1",
            line,
        )
        out_lines.append(line)
    return "\n".join(out_lines)


def _clean_xml_whitespace(root: ET.Element) -> None:
    for node in root.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None


def _parse_spice_num(value: str | float | int) -> tuple[float, str]:
    """Parse a number or SPICE unit string into (float_val, display_str)."""
    if isinstance(value, (int, float)):
        num = float(value)
        return num, format(num, ".12g")
    text = str(value).strip()
    try:
        return parse_spice_value(text)
    except Exception:
        num = float(parse_spice_scalar(text))
        return num, text


def _param_lists(comp: ET.Element) -> tuple[list[ET.Element], list[ET.Element]]:
    pl = comp.find(".//CiaParamList")
    if pl is None:
        return [], []
    return pl.findall("./doubles/Item"), pl.findall("./parameters/Item")


def _set_param_slot(
    doubles: list[ET.Element],
    params: list[ET.Element],
    idx: int,
    num: float,
    disp: str,
) -> None:
    if idx < len(doubles):
        doubles[idx].set("Value", format(num, ".17g"))
    if idx < len(params):
        params[idx].set("Value", _asc(disp))


def _set_symbol_text(
    sym_item: ET.Element | None,
    refdes: str | None = None,
    val_text: str | None = None,
) -> None:
    if sym_item is None:
        return
    sym = sym_item.find("./CIITSymbolComp")
    if sym is None:
        return
    if refdes is not None:
        name_el = sym.find("./Objects/Item/CIITSymTextCompName")
        if name_el is not None:
            name_el.set("Output", _asc(refdes))
    if val_text is not None:
        val_el = sym.find("./Objects/Item/CIITSymTextCompValue")
        if val_el is not None:
            val_el.set("Output", _asc(val_text))


def _export_spice_from_root(
    root: ET.Element,
    title: str = "Exported from .ms14",
    include_instruments: bool = False,
) -> dict[str, Any]:
    """Extract a clean runnable SPICE netlist from a parsed Multisim XML tree."""
    nodes_by_id: dict[str, str] = {}
    ports_by_id: dict[str, tuple[str, str]] = {}
    models_by_id: dict[str, tuple[str, str]] = {}
    instrument_refs: set[str] = set()

    for node in root.iter("CSourceSymbolCollectNode"):
        long_name = _strip_asc(node.get("CompLongName"))
        if "#" in long_name:
            instrument_refs.add(long_name.split("#", 1)[0].strip().upper())

    port_to_node: dict[str, str] = {}
    for item in root.iter("Item"):
        n = item.find("./CiNode")
        if n is not None and item.get("CiID"):
            nid = item.get("CiID", "")
            nodes_by_id[nid] = _strip_asc(n.get("LocalName"))
            for pref in n.findall("./Ports/Item"):
                pid = pref.get("CiID")
                if pid:
                    port_to_node[pid] = nid

    for item in root.iter("Item"):
        p = item.find("./CiPort")
        if p is not None and item.get("CiID"):
            pid = item.get("CiID", "")
            nid = p.get("Net") or port_to_node.get(pid, "")
            if not nid:
                n_el = p.find("./Nodes/Item")
                if n_el is not None:
                    nid = n_el.get("CiID") or ""
            ports_by_id[pid] = (_strip_asc(p.get("LocalName")), nid)
        m = item.find("./CiModel")
        if m is not None and item.get("CiID"):
            cs = m.find(".//CiaCString")
            models_by_id[item.get("CiID", "")] = (
                _strip_asc(m.get("LocalName")),
                _strip_asc(cs.get("String")) if cs is not None else "",
            )

    lines: list[str] = [f"* {title}"]
    used_models: dict[str, str] = {}
    referenced_nodes: set[str] = set()
    components: list[dict[str, Any]] = []
    warnings: list[str] = []
    floating_counter = 0

    for item in root.iter("Item"):
        c = item.find("./CiComponent")
        if c is None:
            continue
        ref = _strip_asc(c.get("LocalName")).strip()
        if not ref or ref == "0" or ref.upper().startswith("GND"):
            continue
        ref_upper = ref.upper()
        if not include_instruments and (
            ref_upper.startswith(_INSTRUMENT_PREFIXES) or ref_upper in instrument_refs
        ):
            continue

        tmpl_el = c.find(".//CiaSpiceTmpltExprt")
        if tmpl_el is None:
            continue
        tmpl = _strip_asc(tmpl_el.get("String")).strip()
        if not tmpl:
            continue

        # Strip Multisim conditional macros and interactive comment blocks first.
        tmpl_clean = re.sub(r"%v\d+\?[^;]*;", "", tmpl)
        tmpl_lines = [
            ln for ln in tmpl_clean.splitlines() if not ln.lstrip().startswith("*")
        ]
        card = "\n".join(tmpl_lines).strip()
        if not card:
            continue

        # Strip Multisim resistor vres%p model suffix if present so ngspice stays clean.
        card = re.sub(r"\s+vres%p\b", "", card)
        card = re.sub(r"(?im)^\s*\.model\s+vres%p\b[^\n]*\n?", "", card).strip()

        port_net: dict[str, str] = {}
        floating_pins: list[str] = []
        for pref in c.findall("./Ports/Item"):
            pid = pref.get("CiID", "")
            pname, nid = ports_by_id.get(pid, ("", ""))
            if nid and nid in nodes_by_id:
                net_name = nodes_by_id[nid]
                port_net[pname] = net_name
                referenced_nodes.add(net_name)
            else:
                floating_counter += 1
                nc = f"__nc_{ref}_{floating_counter}"
                port_net[pname] = nc
                floating_pins.append(pname or pid)

        if floating_pins and ref_upper not in instrument_refs:
            # Allow 741 BAL1/BAL2 unconnected offset-null pins without warning noise.
            non_optional = [
                pin for pin in floating_pins if pin.upper() not in {"BAL1", "BAL2", "NC"}
            ]
            if non_optional:
                warnings.append(f"{ref}: unconnected pin(s) {', '.join(non_optional)}")

        card = card.replace("%p", ref)
        doubles_el, params_el = _param_lists(c)
        params = [_strip_asc(x.get("Value")) for x in params_el]
        doubles = [x.get("Value") or "" for x in doubles_el]
        for idx in range(max(len(params), len(doubles)) - 1, -1, -1):
            token = f"#{idx}"
            if token not in card:
                continue
            d_val = doubles[idx].strip() if idx < len(doubles) else ""
            p_val = params[idx].strip() if idx < len(params) else ""
            val = d_val or p_val or "0"
            if p_val and d_val:
                try:
                    p_num = float(parse_spice_scalar(p_val))
                    d_num = float(d_val)
                    # On 5T_Virtual etc., Multisim stores unscaled doubles; keep scaled param.
                    if d_num != 0.0 and abs(p_num - d_num) / max(abs(p_num), 1e-30) > 1e-3:
                        val = re.sub(r"(?i)([0-9.])M\b", r"\1MEG", p_val)
                except Exception:
                    val = d_val
            card = card.replace(token, val)

        card = re.sub(
            r"%t([A-Za-z0-9_+-]+)",
            lambda m: port_net.get(m.group(1), "0"),
            card,
        )

        mid = c.get("Model") or ""
        if "%m" in card:
            mname, mbody = models_by_id.get(mid, ("", ""))
            safe_mname = (
                f"M_{mname}" if mname and not mname[0].isalpha() else mname
            )
            if safe_mname:
                if safe_mname != mname and mbody:
                    mbody = re.sub(
                        rf"(?im)^(\s*\.(?:SUBCKT|MODEL)\s+){re.escape(mname)}\b",
                        rf"\g<1>{safe_mname}",
                        mbody,
                    )
                card = card.replace("%m", safe_mname)
                if mbody:
                    used_models[safe_mname] = _sanitize_ewb_spice_units(mbody)
                else:
                    warnings.append(f"{ref}: missing body for model {mname}")
            else:
                warnings.append(f"{ref}: missing referenced model")

        # Keep clean 5T_Virtual ngspice compatibility if present.
        if "5T_Virtual" in card and ".subckt 5T_Virtual" in card:
            card = re.sub(
                r"(?i)\b(Rin|Rcm1|Rcm2|Ibias1|BW|SR|Rout|Iomax|Vos|Ibias|Ioffset)=([0-9.]+)M\b",
                r"\1=\2MEG",
                card,
            )

        lines.append(card)
        components.append({"refdes": ref, "pins": port_net, "model": mid or None})

    if "0" not in referenced_nodes:
        warnings.append("missing_ground: no component pin is connected to node 0")

    for mname, mbody in used_models.items():
        lines.append(mbody.strip())
    lines.append(".end")

    return {
        "netlist": "\n".join(lines) + "\n",
        "nodes": sorted(referenced_nodes),
        "components": components,
        "models": sorted(used_models.keys()),
        "warnings": warnings,
    }


def export_ms14_spice(
    ms14_path: str,
    output_spice: str | None = None,
    include_instruments: bool = False,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Decode an .ms14 schematic and export a clean, ngspice-runnable SPICE netlist."""
    src = Path(ms14_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f".ms14 file not found: {src}")
    active_codec = codec or Ms14Codec()

    with tempfile.TemporaryDirectory(prefix="ms14_sp_") as tmp:
        xml_tmp = Path(tmp) / "design.xml"
        active_codec.decode(str(src), str(xml_tmp))
        root = parse_native_xml(xml_tmp).getroot()

    exported = _export_spice_from_root(
        root,
        title=f"Exported from {src.name}",
        include_instruments=include_instruments,
    )
    out_path: str | None = None
    if output_spice:
        dest = Path(output_spice).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(exported["netlist"], encoding="utf-8", newline="\n")
        out_path = str(dest)

    return {
        "ms14": str(src),
        "output_spice": out_path,
        "component_count": len(exported["components"]),
        "node_count": len(exported["nodes"]),
        "nodes": exported["nodes"],
        "models": exported["models"],
        "warnings": exported["warnings"],
        "netlist": exported["netlist"],
    }


def update_component_params(
    ms14_path: str,
    updates: dict[str, dict[str, Any]],
    output_ms14: str | None = None,
    overwrite: bool = False,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Update component parameters offline in an .ms14 file without COM overhead.

    Supported per-refdes update keys:
      - ``value``: R/C/L value (e.g. ``"22k"``, ``100e-9``), DC voltage, or pot total resistance
      - ``pot_pct``: Potentiometer wiper percentage ``0..100``
      - ``ac_vpk``, ``ac_freq``, ``ac_offset``, ``ac_mag``, ``ac_phase``: SIN/AC source settings
      - ``pulse_v1``, ``pulse_v2``, ``pulse_td``, ``pulse_tr``, ``pulse_tf``, ``pulse_pw``, ``pulse_per``
      - ``zener_bv``: Zener breakdown voltage ``BV`` inside the component's ``CiModel``
      - ``label``: Visible schematic value label override
    """
    src = Path(ms14_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f".ms14 file not found: {src}")
    if not updates:
        raise ValueError("updates mapping must not be empty")

    if output_ms14:
        dest = Path(output_ms14).expanduser().resolve()
    elif overwrite:
        dest = src
    else:
        dest = src.with_name(f"{src.stem}_mod.ms14")
    if dest == src and not overwrite:
        raise FileExistsError(f"Refusing to overwrite {dest} without overwrite=True")
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {dest} (pass overwrite=True)")

    active_codec = codec or Ms14Codec()
    norm_updates = {str(k).strip().upper(): dict(v) for k, v in updates.items()}

    with tempfile.TemporaryDirectory(prefix="ms14_upd_") as tmp:
        xml_tmp = Path(tmp) / "design.xml"
        active_codec.decode(str(src), str(xml_tmp))
        tree = parse_native_xml(xml_tmp)
        root = tree.getroot()

        symbols_by_id: dict[str, ET.Element] = {}
        models_by_id: dict[str, ET.Element] = {}
        for item in root.iter("Item"):
            if item.find("./CIITSymbolComp") is not None and item.get("ID"):
                symbols_by_id[item.get("ID", "")] = item
            if item.find("./CiModel") is not None and item.get("CiID"):
                models_by_id[item.get("CiID", "")] = item

        updated: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()

        for item in root.iter("Item"):
            comp = item.find("./CiComponent")
            if comp is None:
                continue
            ref = _strip_asc(comp.get("LocalName")).strip()
            spec = norm_updates.get(ref.upper())
            if spec is None:
                continue
            seen.add(ref.upper())
            sym_item = symbols_by_id.get(comp.get("SymCompID", ""))
            sym = sym_item.find("./CIITSymbolComp") if sym_item is not None else None
            doubles, params = _param_lists(comp)
            tmpl_el = comp.find(".//CiaSpiceTmpltExprt")
            tmpl = _strip_asc(tmpl_el.get("String")) if tmpl_el is not None else ""
            tmpl_low = tmpl.lower()
            applied: dict[str, Any] = {}

            is_pot = "potentiometer" in tmpl_low or "pot_pct" in spec
            if is_pot:
                cur_total_str = _strip_asc(params[5].get("Value")) if len(params) > 5 else "10k"
                if "value" in spec:
                    total_r, disp_r = _parse_spice_num(spec["value"])
                    _set_param_slot(doubles, params, 5, total_r, disp_r)
                    applied["value"] = disp_r
                else:
                    total_r, disp_r = _parse_spice_num(cur_total_str)

                cur_pct = 50.0
                m_pct = re.search(r"(?m)^\*\s+([\d.]+)\s+VARIABLE\s+setting\b", tmpl)
                if m_pct:
                    cur_pct = float(m_pct.group(1))
                pct = float(spec.get("pot_pct", cur_pct))
                pct = max(0.0, min(100.0, pct))
                factor = max(1e-7, min(0.9999999, pct / 100.0))
                r12 = factor * total_r
                r23 = (1.0 - factor) * total_r

                new_tmpl = re.sub(
                    r"(?m)^\*\s+[\d.]+\s+VARIABLE\s+setting\b",
                    f"*  {pct:<15.1f} VARIABLE  setting",
                    tmpl,
                )
                new_tmpl = re.sub(
                    r"(?ms)\.subckt Potentiometer%p 1 2 3.*?\.ends",
                    f".subckt Potentiometer%p 1 2 3\nR1 1 2  {r12:.6g}\nR2 2 3  {r23:.6g}\n.ends",
                    new_tmpl,
                )
                if tmpl_el is not None:
                    tmpl_el.set("String", _asc(new_tmpl))
                for cs in comp.findall(".//CiaCollString"):
                    items = cs.findall("./strings/Item")
                    if len(items) >= 16 and "BEGIN-INTERACT" in _strip_asc(items[5].get("Value")):
                        items[5].set("Value", _asc(new_tmpl))
                        items[15].set("Value", _asc(f"0.000000;{pct:.6f};"))
                if sym is not None:
                    for txt in sym.iter("CIITVariableSymText"):
                        txt.set("Output", _asc(f"{pct:.0f} %"))
                if "pot_pct" in spec:
                    applied["pot_pct"] = pct
                _set_symbol_text(sym_item, val_text=spec.get("label") or f"{disp_r}\nKey=A")

            elif "zener_bv" in spec:
                bv = float(spec["zener_bv"])
                mid = comp.get("Model") or ""
                mitem = models_by_id.get(mid)
                if mitem is not None:
                    cs = mitem.find(".//CiaCString")
                    if cs is not None:
                        mcard = _strip_asc(cs.get("String"))
                        if re.search(r"(?i)\bBV\s*=", mcard):
                            mcard = re.sub(r"(?i)\bBV\s*=\s*[^\s)]+", f"BV={bv:g}", mcard)
                        else:
                            mcard = re.sub(r"\)\s*$", f" BV={bv:g})", mcard)
                        cs.set("String", _asc(mcard))
                for cs in comp.findall(".//CiaCollString"):
                    items = cs.findall("./strings/Item")
                    if len(items) >= 6 and ".MODEL" in _strip_asc(items[5].get("Value")).upper():
                        mcard = _strip_asc(items[5].get("Value"))
                        if re.search(r"(?i)\bBV\s*=", mcard):
                            mcard = re.sub(r"(?i)\bBV\s*=\s*[^\s)]+", f"BV={bv:g}", mcard)
                            items[5].set("String" if "String" in items[5].attrib else "Value", _asc(mcard))
                applied["zener_bv"] = bv
                if "label" in spec:
                    _set_symbol_text(sym_item, val_text=str(spec["label"]))

            elif tmpl_low.startswith("v%p") and "sin(" in tmpl_low:
                if "ac_vpk" in spec or "value" in spec:
                    num, disp = _parse_spice_num(spec.get("ac_vpk", spec.get("value")))
                    _set_param_slot(doubles, params, 1, num, disp)
                    applied["ac_vpk"] = disp
                if "ac_offset" in spec:
                    num, disp = _parse_spice_num(spec["ac_offset"])
                    _set_param_slot(doubles, params, 3, num, disp)
                    applied["ac_offset"] = disp
                if "ac_freq" in spec:
                    num, disp = _parse_spice_num(spec["ac_freq"])
                    _set_param_slot(doubles, params, 5, num, disp)
                    applied["ac_freq"] = disp
                if "ac_mag" in spec:
                    num, disp = _parse_spice_num(spec["ac_mag"])
                    _set_param_slot(doubles, params, 13, num, disp)
                    applied["ac_mag"] = disp
                if "ac_phase" in spec:
                    num, disp = _parse_spice_num(spec["ac_phase"])
                    _set_param_slot(doubles, params, 15, num, disp)
                    applied["ac_phase"] = disp
                vpk_disp = _strip_asc(params[1].get("Value")) if len(params) > 1 else ""
                freq_disp = _strip_asc(params[5].get("Value")) if len(params) > 5 else ""
                _set_symbol_text(
                    sym_item,
                    val_text=spec.get("label") or f"{vpk_disp}Vpk\n{freq_disp}Hz",
                )

            elif tmpl_low.startswith("v%p") and "pulse(" in tmpl_low:
                slot_map = {
                    "pulse_v1": 1,
                    "pulse_v2": 3,
                    "pulse_td": 5,
                    "pulse_tr": 7,
                    "pulse_tf": 9,
                    "pulse_pw": 11,
                    "pulse_per": 13,
                    "ac_mag": 15,
                }
                for key, slot in slot_map.items():
                    if key in spec:
                        num, disp = _parse_spice_num(spec[key])
                        _set_param_slot(doubles, params, slot, num, disp)
                        applied[key] = disp
                if "label" in spec:
                    _set_symbol_text(sym_item, val_text=str(spec["label"]))

            elif tmpl_low.startswith("v%p") and " dc " in tmpl_low:
                if "value" in spec:
                    num, disp = _parse_spice_num(spec["value"])
                    _set_param_slot(doubles, params, 1, num, disp)
                    if tmpl_el is not None and "#1" not in tmpl:
                        new_tmpl = re.sub(
                            r"(?i)\bDC\s+[^\s]+",
                            f"DC {format(num, '.12g')}",
                            tmpl,
                        )
                        tmpl_el.set("String", _asc(new_tmpl))
                    _set_symbol_text(sym_item, val_text=spec.get("label") or f"{disp}V")
                    applied["value"] = disp
                elif "label" in spec:
                    _set_symbol_text(sym_item, val_text=str(spec["label"]))

            else:
                if "value" in spec:
                    num, disp = _parse_spice_num(spec["value"])
                    _set_param_slot(doubles, params, 1, num, disp)
                    unit_suffix = ""
                    if tmpl_low.startswith("c%p"):
                        unit_suffix = "F" if not disp.lower().endswith("f") else ""
                    elif tmpl_low.startswith("l%p"):
                        unit_suffix = "H" if not disp.lower().endswith("h") else ""
                    _set_symbol_text(
                        sym_item,
                        val_text=spec.get("label") or f"{disp}{unit_suffix}",
                    )
                    applied["value"] = disp
                elif "label" in spec:
                    _set_symbol_text(sym_item, val_text=str(spec["label"]))

            updated[ref] = applied

        missing = [
            k for k in updates.keys() if str(k).strip().upper() not in seen
        ]
        _clean_xml_whitespace(root)
        write_native_xml(tree, xml_tmp)
        active_codec.encode(str(xml_tmp), str(dest))

    return {
        "source_ms14": str(src),
        "output_ms14": str(dest),
        "updated": updated,
        "missing_refdes": missing,
    }


def _parse_wrdata_table(path: Path) -> tuple[list[str], list[list[float]]]:
    lines = [
        ln.strip()
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    if not lines:
        return [], []
    headers = lines[0].split()
    rows: list[list[float]] = []
    for ln in lines[1:]:
        parts = ln.split()
        if len(parts) != len(headers):
            continue
        try:
            rows.append([float(x) for x in parts])
        except ValueError:
            continue
    return headers, rows


def _downsample_rows(rows: list[list[float]], max_points: int) -> list[list[float]]:
    if max_points <= 0 or len(rows) <= max_points:
        return rows
    n = len(rows)
    if max_points == 1:
        return [rows[0]]
    indices = [round(i * (n - 1) / (max_points - 1)) for i in range(max_points)]
    dedup: list[int] = []
    for idx in indices:
        if not dedup or dedup[-1] != idx:
            dedup.append(idx)
    return [rows[idx] for idx in dedup]


def _measure_transient(times: list[float], vals: list[float]) -> dict[str, Any]:
    if not times or not vals:
        return {}
    vmin = min(vals)
    vmax = max(vals)
    vpp = vmax - vmin
    vavg = sum(vals) / len(vals)
    vrms = math.sqrt(sum(v * v for v in vals) / len(vals))
    out: dict[str, Any] = {
        "v_min": round(vmin, 6),
        "v_max": round(vmax, 6),
        "v_pp": round(vpp, 6),
        "v_avg": round(vavg, 6),
        "v_rms": round(vrms, 6),
    }

    # Measure steady-state frequency & duty cycle on second half of window.
    if len(times) >= 16 and vpp > 1e-4:
        half = len(times) // 2
        st_t = times[half:]
        st_v = vals[half:]
        mid = 0.5 * (max(st_v) + min(st_v))
        span = max(st_v) - min(st_v)
        if span > 1e-4:
            hyst = 0.1 * span
            hi_th = mid + hyst
            lo_th = mid - hyst
            state = st_v[0] >= mid
            rises: list[float] = []
            falls: list[float] = []
            for idx in range(1, len(st_v)):
                t0, t1 = st_t[idx - 1], st_t[idx]
                v0, v1 = st_v[idx - 1], st_v[idx]
                if not state and v1 >= hi_th and v1 > v0:
                    frac = (mid - v0) / (v1 - v0)
                    frac = max(0.0, min(1.0, frac))
                    rises.append(t0 + frac * (t1 - t0))
                    state = True
                elif state and v1 <= lo_th and v1 < v0:
                    frac = (mid - v0) / (v1 - v0)
                    frac = max(0.0, min(1.0, frac))
                    falls.append(t0 + frac * (t1 - t0))
                    state = False
            if len(rises) >= 2:
                periods = [rises[i + 1] - rises[i] for i in range(len(rises) - 1)]
                avg_period = sum(periods) / len(periods)
                if avg_period > 0:
                    out["period_s"] = avg_period
                    out["freq_hz"] = round(1.0 / avg_period, 4)
                    # Duty cycle from matching rise->fall pairs
                    duties: list[float] = []
                    for i in range(len(rises) - 1):
                        r0, r1 = rises[i], rises[i + 1]
                        f_in = [f for f in falls if r0 < f < r1]
                        if f_in:
                            duties.append((f_in[0] - r0) / (r1 - r0) * 100.0)
                    if duties:
                        out["duty_pct"] = round(sum(duties) / len(duties), 2)
    return out


def _measure_ac(freqs: list[float], mags_db: list[float]) -> dict[str, Any]:
    if not freqs or not mags_db:
        return {}
    max_db = max(mags_db)
    idx_max = mags_db.index(max_db)
    thresh = max_db - 3.0
    above = [i for i, m in enumerate(mags_db) if m >= thresh]
    f_low = freqs[above[0]] if above and above[0] > 0 else None
    f_high = freqs[above[-1]] if above and above[-1] < len(freqs) - 1 else None
    out: dict[str, Any] = {
        "mag_db_max": round(max_db, 4),
        "freq_at_max_hz": round(freqs[idx_max], 4),
        "start_db": round(mags_db[0], 4),
        "end_db": round(mags_db[-1], 4),
    }
    if f_low is not None:
        out["f_low_3db_hz"] = round(f_low, 4)
    if f_high is not None:
        out["f_high_3db_hz"] = round(f_high, 4)
    if f_low is not None and f_high is not None and f_high > f_low:
        out["bw_hz"] = round(f_high - f_low, 4)
    return out


def simulate_ms14(
    ms14_path: str,
    analysis: str = "tran",
    nodes: list[str] | None = None,
    stop_time: str = "10m",
    step_time: str | None = None,
    start_time: str = "0",
    f_start: float = 10.0,
    f_stop: float = 1e6,
    points_per_decade: int = 20,
    uic: bool = False,
    backend: str = "ngspice",
    max_points: int = 400,
    extra_commands: str = "",
    timeout: float = 30.0,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Run a fast closed-loop simulation directly on an existing .ms14 schematic.

    Default ``backend="ngspice"`` runs in <0.5s with zero COM overhead, cleans up
    all temporary directories automatically, downsamples waveform series, and
    computes DC/PP/RMS/frequency/duty/3dB bandwidth metrics.
    """
    mode = analysis.strip().lower()
    if mode not in {"op", "tran", "ac"}:
        raise ValueError("analysis must be one of: 'op', 'tran', 'ac'")
    backend_norm = backend.strip().lower()
    if backend_norm not in {"ngspice", "multisim"}:
        raise ValueError("backend must be 'ngspice' or 'multisim'")

    exported = export_ms14_spice(ms14_path, include_instruments=False, codec=codec)
    netlist = exported["netlist"]
    avail_nodes = [
        n for n in exported["nodes"] if n != "0" and not n.startswith("__nc_")
    ]
    if nodes:
        target_nodes = [n.strip() for n in nodes if n.strip() and n.strip() != "0"]
    else:
        target_nodes = avail_nodes[:12]

    if not target_nodes:
        raise ValueError("No non-ground circuit nodes found to probe")

    for n in target_nodes:
        if not _SAFE_SPICE_IDENT_RE.match(n):
            raise ValueError(f"Unsafe node name for SPICE probing: {n!r}")

    if backend_norm == "multisim":
        from multisim_mcp import server

        if mode == "op":
            cmds = "op\n" + " ".join(f"print v({n})" for n in target_nodes)
        elif mode == "tran":
            step_val = step_time or f"{float(parse_spice_scalar(stop_time)) / 1000.0:.6g}"
            cmds = f"tran {step_val} {stop_time} {start_time}" + (" uic" if uic else "")
        else:
            cmds = f"ac dec {int(points_per_decade)} {f_start:g} {f_stop:g}"
        return server.run_spice_netlist(
            netlist=netlist,
            commands=cmds,
            timeout=max(timeout, 60.0),
            max_points=max_points,
            backend="multisim",
        )

    ng_exe = resolve_ngspice_executable()
    if ng_exe is None:
        raise RuntimeError("ngspice_con.exe is not available on this host")

    # Strip trailing .end so we can append our .control block cleanly.
    body_lines = netlist.rstrip().splitlines()
    if body_lines and body_lines[-1].strip().lower() == ".end":
        body_lines = body_lines[:-1]

    if mode == "tran":
        stop_sec = float(parse_spice_scalar(stop_time))
        step_expr = step_time or f"{max(stop_sec / 2000.0, 1e-12):.6g}"
        sim_cmd = f"tran {step_expr} {stop_time} {start_time}" + (" uic" if uic else "")
        vec_expr = " ".join(f"v({n})" for n in target_nodes)
    elif mode == "ac":
        sim_cmd = f"ac dec {int(points_per_decade)} {f_start:g} {f_stop:g}"
        vec_expr = " ".join(f"vdb({n}) vp({n})" for n in target_nodes)
    else:
        sim_cmd = "op"
        vec_expr = " ".join(f"v({n})" for n in target_nodes)

    ctrl_lines = [
        ".control",
        "set wr_vecnames",
        "set wr_singlescale",
    ]
    if extra_commands.strip():
        for raw_line in extra_commands.splitlines():
            clean = raw_line.strip()
            if clean and any(
                clean.lower().startswith(p)
                for p in ("option ", "set ", "ic ", "nodeset ")
            ):
                ctrl_lines.append(clean)
    ctrl_lines.extend(
        [
            sim_cmd,
            f"wrdata sim_out.dat {vec_expr}",
            "quit 0",
            ".endc",
            ".end",
        ]
    )
    deck = "\n".join(body_lines + ctrl_lines) + "\n"

    with tempfile.TemporaryDirectory(prefix="ms14_ng_") as tmp:
        tmp_path = Path(tmp)
        cir_path = tmp_path / "circuit.cir"
        log_path = tmp_path / "run.log"
        dat_path = tmp_path / "sim_out.dat"
        cir_path.write_text(deck, encoding="utf-8", newline="\n")

        proc = subprocess.run(
            [str(ng_exe), "-b", "-o", str(log_path), str(cir_path)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        log_text = (
            log_path.read_text(encoding="utf-8", errors="replace")
            if log_path.is_file()
            else (proc.stderr or proc.stdout or "")
        )
        if proc.returncode != 0 or not dat_path.is_file():
            return {
                "success": False,
                "backend": "ngspice",
                "analysis": mode,
                "ms14": str(Path(ms14_path).expanduser().resolve()),
                "warnings": exported["warnings"],
                "error": f"ngspice exited with code {proc.returncode}",
                "log_tail": "\n".join(log_text.splitlines()[-25:]),
            }

        headers, all_rows = _parse_wrdata_table(dat_path)

    if not headers or not all_rows:
        return {
            "success": False,
            "backend": "ngspice",
            "analysis": mode,
            "ms14": str(Path(ms14_path).expanduser().resolve()),
            "warnings": exported["warnings"],
            "error": "Simulation produced no data rows",
            "log_tail": "\n".join(log_text.splitlines()[-25:]),
        }

    measurements: dict[str, Any] = {}
    if mode == "op":
        row0 = all_rows[0]
        # wrdata op output puts first vector as scale or col 1..N; match headers
        for col_idx, col_name in enumerate(headers):
            if col_name.lower().startswith("v("):
                node_name = col_name[2:-1]
                measurements[node_name] = {"dc_v": round(row0[col_idx], 6)}
        # If first column wasn't v(...), still check requested target_nodes by index
        if not measurements and len(row0) >= len(target_nodes):
            for idx, node_name in enumerate(target_nodes):
                val = row0[min(idx + 1, len(row0) - 1)]
                measurements[node_name] = {"dc_v": round(val, 6)}
    elif mode == "tran":
        times = [r[0] for r in all_rows]
        for idx, node_name in enumerate(target_nodes):
            col_idx = idx + 1
            if col_idx < len(headers):
                vals = [r[col_idx] for r in all_rows]
                measurements[node_name] = _measure_transient(times, vals)
    elif mode == "ac":
        freqs = [r[0] for r in all_rows]
        for idx, node_name in enumerate(target_nodes):
            db_col = 1 + 2 * idx
            ph_col = 2 + 2 * idx
            if db_col < len(headers):
                mags = [r[db_col] for r in all_rows]
                m_info = _measure_ac(freqs, mags)
                if ph_col < len(headers):
                    m_info["phase_deg_at_max"] = round(
                        math.degrees(all_rows[mags.index(max(mags))][ph_col]), 2
                    )
                measurements[node_name] = m_info

    sampled = _downsample_rows(all_rows, max_points)
    return {
        "success": True,
        "backend": "ngspice",
        "analysis": mode,
        "ms14": str(Path(ms14_path).expanduser().resolve()),
        "probed_nodes": target_nodes,
        "available_nodes": avail_nodes,
        "raw_points": len(all_rows),
        "returned_points": len(sampled),
        "columns": headers,
        "rows": sampled,
        "measurements": measurements,
        "warnings": exported["warnings"],
    }
