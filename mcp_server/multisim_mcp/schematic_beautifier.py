"""Textbook-grade schematic beautifier and clean Manhattan MST / power-rail router."""

from __future__ import annotations

import copy
import itertools
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable
import xml.etree.ElementTree as ET

from multisim_mcp import component_placement, schematic_builder as sb
from multisim_mcp.ascii_paths import ascii_output_path
from multisim_mcp.multisim_client import Ms14Codec
from multisim_mcp.native_xml import parse_native_xml, write_native_xml
from multisim_mcp.orthogonal_routing import crosses_box, pin_escape, rectangle, route_pins, segment_relation


_ROTATION_MATRICES: dict[int, dict[str, str]] = {
    0: {"M00": "1.", "M01": "0.", "M10": "0.", "M11": "1."},
    90: {"M00": "0.", "M01": "1.", "M10": "-1.", "M11": "0."},
    180: {"M00": "-1.", "M01": "0.", "M10": "0.", "M11": "-1."},
    270: {"M00": "0.", "M01": "-1.", "M10": "1.", "M11": "0."},
}


def _snap18(v: float) -> float:
    return float(round(v / 18.0) * 18)


def _strip_asc(v: str | None) -> str:
    s = v or ""
    return s[4:] if s.startswith("&ASC") else s


def _template_dirs() -> list[Path]:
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
    for d in _template_dirs():
        p = d / name
        if p.is_file():
            return copy.deepcopy(parse_native_xml(p).getroot())
    return copy.deepcopy(sb._load_template(name))


def _build_node_and_port_maps(
    root: ET.Element,
) -> tuple[dict[str, tuple[str, ET.Element]], dict[str, tuple[str, str]]]:
    """Return (nodes_by_id, ports_by_id) supporting CiNode/Ports, CiPort/Nodes, and CiPort/@Net."""
    nodes_by_id: dict[str, tuple[str, ET.Element]] = {}
    port_to_node: dict[str, str] = {}
    for item in root.iter("Item"):
        n = item.find("./CiNode")
        if n is not None and item.get("CiID"):
            nid = item.get("CiID", "")
            nodes_by_id[nid] = (_strip_asc(n.get("LocalName")), item)
            for pref in n.findall("./Ports/Item"):
                pid = pref.get("CiID")
                if pid:
                    port_to_node[pid] = nid

    ports_by_id: dict[str, tuple[str, str]] = {}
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
    return nodes_by_id, ports_by_id


def _snapshot_connectivity(root: ET.Element) -> dict[str, dict[str, str]]:
    """Return {refdes: {port_name: net_name}} for all non-GND components."""
    nodes_by_id, ports_by_id = _build_node_and_port_maps(root)

    conn_map: dict[str, dict[str, str]] = {}
    for item in root.iter("Item"):
        c = item.find("./CiComponent")
        if c is None:
            continue
        ref = _strip_asc(c.get("LocalName")).strip()
        if not ref or ref == "0" or ref.upper().startswith("GND"):
            continue
        pdict: dict[str, str] = {}
        for pref in c.findall("./Ports/Item"):
            pid = pref.get("CiID", "")
            pname, nid = ports_by_id.get(pid, ("", ""))
            if nid and nid in nodes_by_id:
                pdict[pname] = nodes_by_id[nid][0]
        conn_map[ref] = pdict
    return conn_map


def _measure_visual_quality(root: ET.Element) -> dict[str, Any]:
    """Measure wire length, bends, crossings, symbol-wire collisions, and stray red dots."""
    placement = component_placement.collect_placement(root)
    boxes = [rec["box"] for rec in placement.values() if "width" in rec["box"]]
    box_by_ref = {b["refdes"]: b for b in boxes}

    endpoints = component_placement._endpoint_table(root)
    endpoint_owner: dict[str, str] = {}
    for ref, rec in placement.items():
        for eid in rec["endpoint_ids"].values():
            endpoint_owner[eid] = ref

    total_len = 0.0
    bends = 0
    wire_count = 0
    segs_by_net: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    collisions = 0

    for item in root.iter("Item"):
        link = item.find("./CIITLinkComp")
        if link is None:
            continue
        wire_count += 1
        node_id = link.get("Node") or ""
        c1 = link.get("Connect1") or ""
        c2 = link.get("Connect2") or ""
        own1 = endpoint_owner.get(c1)
        own2 = endpoint_owner.get(c2)
        pts_el = link.find("./Points")
        pts: list[tuple[float, float]] = []
        if pts_el is not None:
            for pt in pts_el.findall("./Item"):
                pts.append((float(pt.get("X", "0")), float(pt.get("Y", "0"))))
        if len(pts) >= 2:
            bends += max(0, len(pts) - 2)
            for a, b in zip(pts, pts[1:]):
                total_len += abs(a[0] - b[0]) + abs(a[1] - b[1])
                segs_by_net.append((node_id, a, b))
                if a[0] == b[0] or a[1] == b[1]:
                    for ref, box in box_by_ref.items():
                        if ref in {own1, own2}:
                            continue
                        if crosses_box(a, b, rectangle(box)):
                            collisions += 1

    crossings = 0
    for i in range(len(segs_by_net)):
        n1, a, b = segs_by_net[i]
        if a[0] != b[0] and a[1] != b[1]:
            continue
        for j in range(i + 1, len(segs_by_net)):
            n2, c, d = segs_by_net[j]
            if n1 == n2 or (c[0] != d[0] and c[1] != d[1]):
                continue
            if segment_relation(a, b, c, d) == "crossing":
                crossings += 1

    stray_dots = 0
    for item in root.iter("Item"):
        pin = item.find("./CODPinComp")
        if pin is None:
            continue
        cl = pin.find("./ConnectList")
        if cl is not None and len(cl) >= 2 and "Transformer-M20" in pin.attrib:
            m20 = float(pin.get("Transformer-M20", "0"))
            m21 = float(pin.get("Transformer-M21", "0"))
            if abs(m20) > 1.0 or abs(m21) > 1.0:
                stray_dots += 1

    return {
        "wire_count": wire_count,
        "total_wire_length": round(total_len, 1),
        "bend_count": bends,
        "wire_crossings": crossings,
        "symbol_wire_collisions": collisions,
        "stray_junction_dots": stray_dots,
    }


def _xform_point(el: ET.Element, x: float, y: float) -> tuple[float, float]:
    m00 = float(el.get("Transformer-M00", "1"))
    m01 = float(el.get("Transformer-M01", "0"))
    m10 = float(el.get("Transformer-M10", "0"))
    m11 = float(el.get("Transformer-M11", "1"))
    m20 = float(el.get("Transformer-M20", "0"))
    m21 = float(el.get("Transformer-M21", "0"))
    return (m20 + m00 * x + m10 * y, m21 + m01 * x + m11 * y)


def _collect_symbol_pin_state(
    root: ET.Element,
) -> tuple[
    dict[str, ET.Element],
    dict[str, ET.Element],
    dict[str, list[dict[str, Any]]],
    list[dict[str, Any]],
]:
    """Read nodes, symbols, live pin coordinates per net, and symbol obstacle boxes."""
    nodes_by_id, ports_by_id = _build_node_and_port_maps(root)
    symbols_by_id: dict[str, ET.Element] = {}
    comp_by_sym_id: dict[str, tuple[str, ET.Element]] = {}

    for item in root.iter("Item"):
        if item.find("./CIITSymbolComp") is not None and item.get("ID"):
            symbols_by_id[item.get("ID", "")] = item
        c = item.find("./CiComponent")
        if c is not None and c.get("SymCompID"):
            comp_by_sym_id[c.get("SymCompID", "")] = (
                _strip_asc(c.get("LocalName")).strip(),
                c,
            )

    node_items_by_name = {name: nitem for name, nitem in nodes_by_id.values()}
    connections: dict[str, list[dict[str, Any]]] = {}
    placement_boxes: list[dict[str, Any]] = []

    for sym_id, sym_item in symbols_by_id.items():
        if sym_id not in comp_by_sym_id:
            continue
        refdes, comp = comp_by_sym_id[sym_id]
        sym = sym_item.find("./CIITSymbolComp")
        if sym is None:
            continue

        pin_pts: list[tuple[float, float]] = []
        for pin_sym in sym.iter("CIITPinSymbolComp"):
            port_id = pin_sym.get("PortID") or ""
            conn_item = pin_sym.find(".//Item[@Class='CIITPinConnectorComp']")
            if conn_item is None:
                continue
            conn = conn_item.find("./CIITPinConnectorComp")
            if conn is None:
                continue
            lx = float(conn.get("ptCenterX", "0"))
            ly = float(conn.get("ptCenterY", "0"))
            ix, iy = _xform_point(pin_sym, lx, ly)
            gx_f, gy_f = _xform_point(sym, ix, iy)
            gx, gy = round(gx_f), round(gy_f)
            pin_pts.append((gx, gy))

            pname, net_id = ports_by_id.get(port_id, ("", ""))
            if not net_id or net_id not in nodes_by_id:
                continue
            net_name, _ = nodes_by_id[net_id]
            connections.setdefault(net_name, []).append(
                {
                    "refdes": refdes,
                    "port_name": pname,
                    "x": gx,
                    "y": gy,
                    "symbol": sym_item,
                    "connector_id": conn_item.get("ID", ""),
                }
            )

        placement_boxes.append(
            component_placement.symbol_obstacle_box(refdes, sym, pin_pts)
        )

    return node_items_by_name, comp_by_sym_id, connections, placement_boxes


def _clear_old_wires_and_pins(root: ET.Element) -> tuple[ET.Element, ET.Element, ET.Element]:
    """Strip all CIITLinkComp, CODNodeTextComp, CODPinComp, and symbol pin links."""
    _diagram, composite, _elements, _circuit_item = sb._find_main_diagram(root)
    objects = composite.find("./Objects")
    refs = composite.find("./ReferencedComponents")

    for container in (objects, refs):
        if container is None:
            continue
        for child in list(container):
            cls = child.get("Class", "")
            if cls in {"CIITLinkComp", "CODNodeTextComp", "CODPinComp"}:
                container.remove(child)
            elif any(
                child.find(f"./{tag}") is not None
                for tag in ("CIITLinkComp", "CODNodeTextComp", "CODPinComp")
            ):
                container.remove(child)

    for conn in root.iter("CIITPinConnectorComp"):
        cl = conn.find("./ConnectList")
        if cl is not None:
            sb._clear(cl)

    return objects, refs, composite


def _classify_power_rails(
    root: ET.Element,
    connections: dict[str, list[dict[str, Any]]],
) -> tuple[list[str], list[str]]:
    """Identify positive and negative DC power rails in the circuit."""
    pos_names = {"VCC", "VDD", "V+", "VP", "+5V", "+10V", "+12V", "+15V", "VS+"}
    neg_names = {"VEE", "VSS", "V-", "VN", "-5V", "-10V", "-12V", "-15V", "VS-"}
    pos_rails: list[str] = []
    neg_rails: list[str] = []

    # Also detect DC voltage sources connected between a rail and ground "0".
    vdc_pos: set[str] = set()
    vdc_neg: set[str] = set()
    by_ref_net: dict[str, dict[str, str]] = {}
    for net_name, plist in connections.items():
        for p in plist:
            by_ref_net.setdefault(p["refdes"], {})[p["port_name"]] = net_name

    for item in root.iter("Item"):
        c = item.find("./CiComponent")
        if c is None:
            continue
        ref = _strip_asc(c.get("LocalName")).strip()
        tmpl_el = c.find(".//CiaSpiceTmpltExprt")
        tmpl = _strip_asc(tmpl_el.get("String")).lower() if tmpl_el is not None else ""
        if tmpl.startswith("v%p") and " dc " in tmpl and "sin(" not in tmpl and "pulse(" not in tmpl:
            pmap = by_ref_net.get(ref, {})
            n1 = pmap.get("1")
            n2 = pmap.get("2")
            if n2 == "0" and n1 and n1 != "0":
                vdc_pos.add(n1)
            elif n1 == "0" and n2 and n2 != "0":
                vdc_neg.add(n2)

    for net_name, plist in connections.items():
        if net_name == "0" or len(plist) < 2:
            continue
        u = net_name.upper()
        if u in pos_names or net_name in vdc_pos:
            pos_rails.append(net_name)
        elif u in neg_names or net_name in vdc_neg:
            neg_rails.append(net_name)

    return pos_rails, neg_rails


def _prim_mst(points: list[tuple[float, float]]) -> list[tuple[int, int]]:
    """Compute a Manhattan Minimum Spanning Tree over ``points``."""
    n = len(points)
    if n <= 1:
        return []
    in_tree = [False] * n
    in_tree[0] = True
    edges: list[tuple[int, int]] = []
    for _ in range(n - 1):
        best_d = float("inf")
        best_pair = (0, 0)
        for u in range(n):
            if not in_tree[u]:
                continue
            ux, uy = points[u]
            for v in range(n):
                if in_tree[v]:
                    continue
                vx, vy = points[v]
                d = abs(ux - vx) + abs(uy - vy)
                if d < best_d:
                    best_d = d
                    best_pair = (u, v)
        edges.append(best_pair)
        in_tree[best_pair[1]] = True
    return edges


def route_all_nets_clean(
    root: ET.Element,
    ids: sb.IdAllocator,
    load_tmpl: Callable[[str], ET.Element] = _load_tmpl,
) -> dict[str, Any]:
    """Rebuild all wires, junction dots, and node labels cleanly on ``root``."""
    objects, refs, _composite = _clear_old_wires_and_pins(root)
    node_items_by_name, _comp_map, connections, placement_boxes = _collect_symbol_pin_state(root)

    pos_rails, neg_rails = _classify_power_rails(root, connections)
    pos_set = set(pos_rails)
    neg_set = set(neg_rails)

    # Order nets: short 2-pin signal nets first -> multi-pin signal nets -> power -> GND.
    def _net_sort_key(item: tuple[str, list[dict[str, Any]]]) -> tuple[int, int, float]:
        net_name, conns = item
        if net_name == "0":
            tier = 3
        elif net_name in pos_set or net_name in neg_set:
            tier = 2
        elif len(conns) == 2:
            tier = 0
        else:
            tier = 1
        xs = [c["x"] for c in conns]
        ys = [c["y"] for c in conns]
        span = (max(xs) - min(xs)) + (max(ys) - min(ys)) if conns else 0.0
        return (tier, len(conns), span)

    net_wires: dict[str, list[list[tuple[float, float]]]] = {}
    non_gnd_boxes = [
        b for b in placement_boxes if b["refdes"] != "0" and not b["refdes"].upper().startswith("GND")
    ]
    min_y_all = min((b["y"] for b in placement_boxes), default=180.0)
    max_y_sig = max((b["y"] + b["height"] for b in non_gnd_boxes), default=540.0)

    def _occupied_other(cur_net: str) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        return [
            seg
            for other, paths in net_wires.items()
            if other != cur_net
            for path in paths
            for seg in zip(path, path[1:])
        ]

    def _make_node_text(conns: list[dict[str, Any]]) -> ET.Element:
        nt_item = load_tmpl("nodetext.xml")
        sb._remap_subtree(nt_item, ids)
        nt = nt_item.find("./CODNodeTextComp")
        mid_x = sum(c["x"] for c in conns) / len(conns) + 3
        mid_y = sum(c["y"] for c in conns) / len(conns) - 6
        nt.set("Transformer-M20", f"{mid_x:g}")
        nt.set("Transformer-M21", f"{mid_y:g}")
        sb._clear(nt.find("./Links"))
        return nt_item

    def _reposition_node_text_on_wire(nt_item: ET.Element, paths: list[list[tuple[float, float]]]) -> None:
        if not paths:
            return
        best_seg: tuple[tuple[float, float], tuple[float, float]] | None = None
        best_len = -1.0
        for p in paths:
            for a, b in zip(p, p[1:]):
                seg_len = abs(a[0] - b[0]) + abs(a[1] - b[1])
                bonus = 1.2 if a[1] == b[1] else 1.0
                if seg_len * bonus > best_len:
                    best_len = seg_len * bonus
                    best_seg = (a, b)
        if best_seg is not None:
            a, b = best_seg
            nt = nt_item.find("./CODNodeTextComp")
            nt.set("Transformer-M20", f"{round((a[0] + b[0]) / 2.0):g}")
            nt.set("Transformer-M21", f"{round((a[1] + b[1]) / 2.0 - 8):g}")

    def _append_wire(
        net_name: str,
        node_item: ET.Element,
        nt_item: ET.Element,
        wire_items: list[ET.Element],
        ext_id_1: str,
        ext_id_2: str,
        path: list[tuple[float, float]],
    ) -> None:
        wire_item = load_tmpl("wire_named.xml")
        sb._remap_subtree(wire_item, ids)
        wire = wire_item.find("./CIITLinkComp")
        wire.set("Connect1", ext_id_1)
        wire.set("Connect2", ext_id_2)
        wire.set("Node", node_item.get("CiID"))
        wire.set("NodeText", nt_item.get("ID"))
        pts_el = wire.find("./Points")
        sb._clear(pts_el)
        for px, py in path:
            pts_el.append(ET.Element("Item", {"X": f"{round(px):g}", "Y": f"{round(py):g}"}))
        modifier = wire.find("./ElectricalObject/ModifierInfo/Element")
        value_item = modifier.find("./Item")
        if net_name == "0":
            modifier.set("NetModifier", "&ASCNI_EWB_NET_AUTONAMED")
            value_item.set("Value", "")
        else:
            modifier.set("NetModifier", "&ASCNI_EWB_NET_NAME")
            value_item.set("Value", sb._asc(net_name))
        objects.append(wire_item)
        sb._add_placeholder(refs, wire_item)
        wire_items.append(wire_item)
        net_wires.setdefault(net_name, []).append(path)

    def _route_point_to_point(
        net_name: str,
        node_item: ET.Element,
        nt_item: ET.Element,
        wire_items: list[ET.Element],
        start: dict[str, Any],
        end: dict[str, Any],
        start_ext_id: str,
        end_ext_id: str,
        obstacles: list[dict[str, Any]],
    ) -> None:
        sx, sy = float(start["x"]), float(start["y"])
        ex, ey = float(end["x"]), float(end["y"])
        occupied = _occupied_other(net_name)
        # Prefer clean straight line if completely obstacle-free.
        if (abs(sx - ex) < 1e-6 or abs(sy - ey) < 1e-6) and not any(
            crosses_box((sx, sy), (ex, ey), rectangle(b))
            for b in obstacles
            if b["refdes"] not in {start.get("refdes"), end.get("refdes")}
        ) and not any(
            segment_relation((sx, sy), (ex, ey), c, d) == "overlap"
            for c, d in occupied
        ):
            path = [(sx, sy), (ex, ey)]
        else:
            try:
                path = route_pins(start, end, obstacles, occupied)
            except ValueError:
                if abs(sx - ex) < 1e-6 or abs(sy - ey) < 1e-6:
                    path = [(sx, sy), (ex, ey)]
                else:
                    my = _snap18((sy + ey) / 2.0)
                    path = [(sx, sy), (sx, my), (ex, my), (ex, ey)]
        _append_wire(net_name, node_item, nt_item, wire_items, start_ext_id, end_ext_id, path)

    def _route_cluster_mst(
        net_name: str,
        node_item: ET.Element,
        nt_item: ET.Element,
        wire_items: list[ET.Element],
        conns: list[dict[str, Any]],
        obstacles: list[dict[str, Any]],
    ) -> None:
        if len(conns) < 2:
            return
        if len(conns) == 2:
            _route_point_to_point(
                net_name, node_item, nt_item, wire_items,
                conns[0], conns[1], conns[0]["extpin_id"], conns[1]["extpin_id"],
                obstacles,
            )
            return

        edges = _prim_mst([(float(c["x"]), float(c["y"])) for c in conns])
        adj: dict[int, list[int]] = {i: [] for i in range(len(conns))}
        for u, v in edges:
            adj[u].append(v)
            adj[v].append(u)

        # Every node with MST degree >= 2 gets a clean T-junction outside its pin
        # so each extpin_id obeys Multisim's 1-wire-per-extpin rule.
        port_for_edge: dict[tuple[int, int], tuple[dict[str, Any], str]] = {}
        for idx, conn in enumerate(conns):
            neighbors = adj[idx]
            if len(neighbors) <= 1:
                if neighbors:
                    port_for_edge[(idx, neighbors[0])] = (conn, conn["extpin_id"])
            else:
                ex, ey = pin_escape(conn, placement_boxes, clearance=18.0)
                ex, ey = round(ex), round(ey)
                # Ensure junction isn't inside any obstacle box.
                if any(
                    x0 <= ex <= x1 and y0 <= ey <= y1
                    for b in placement_boxes
                    for x0, y0, x1, y1 in (rectangle(b),)
                ):
                    ex, ey = pin_escape(conn, placement_boxes, clearance=9.0)
                    ex, ey = round(ex), round(ey)
                owner_item, member_ids = sb._make_junction_pins(
                    refs, ex, ey, len(neighbors) + 1, ids
                )
                objects.append(owner_item)
                jnode = {"x": ex, "y": ey, "refdes": conn["refdes"]}
                # Connect component pin -> junction member[0]
                _append_wire(
                    net_name, node_item, nt_item, wire_items,
                    conn["extpin_id"], member_ids[0],
                    [(float(conn["x"]), float(conn["y"])), (float(ex), float(ey))],
                )
                for n_idx, m_id in zip(neighbors, member_ids[1:]):
                    port_for_edge[(idx, n_idx)] = (jnode, m_id)

        for u, v in edges:
            su, ext_u = port_for_edge[(u, v)]
            sv, ext_v = port_for_edge[(v, u)]
            _route_point_to_point(
                net_name, node_item, nt_item, wire_items,
                su, sv, ext_u, ext_v, obstacles,
            )

    pos_rail_idx = 0
    neg_rail_idx = 0

    for net_name, conns in sorted(connections.items(), key=_net_sort_key):
        if len(conns) < 2:
            continue
        node_item = node_items_by_name[net_name]

        routing_obstacles = list(placement_boxes)
        for other, pins in connections.items():
            if other == net_name:
                continue
            for pin in pins:
                ex, ey = pin_escape(pin, placement_boxes)
                px, py = float(pin["x"]), float(pin["y"])
                routing_obstacles.append(
                    {
                        "refdes": "__pin__",
                        "x": min(px, ex) - 3,
                        "y": min(py, ey) - 3,
                        "width": abs(px - ex) + 6,
                        "height": abs(py - ey) + 6,
                    }
                )

        for conn in conns:
            conn["extpin_id"] = sb._make_external_pin(
                refs, conn["connector_id"], conn["x"], conn["y"], ids
            )
            sb._link_symbol_connector(conn["symbol"], conn["connector_id"], conn["extpin_id"])

        nt_item = _make_node_text(conns)
        wire_items: list[ET.Element] = []

        if net_name in pos_set or net_name in neg_set:
            if net_name in pos_set:
                y_rail = _snap18(min_y_all - 36.0 - 27.0 * pos_rail_idx)
                pos_rail_idx += 1
            else:
                y_rail = _snap18(max_y_sig + 36.0 + 27.0 * neg_rail_idx)
                neg_rail_idx += 1

            ordered = sorted(conns, key=lambda c: (float(c["x"]), float(c["y"])))
            taps: list[tuple[dict[str, Any], float]] = []
            for c in ordered:
                taps.append((c, float(c["x"])))

            # Build horizontal bus along y_rail with crisp T-junctions at interior taps.
            tap_nodes: list[tuple[dict[str, Any], str]] = []
            for idx, (conn, tap_x) in enumerate(taps):
                if idx == 0 or idx == len(taps) - 1:
                    # End tap: route directly from pin to end of bus or corner if shared
                    tap_nodes.append((conn, conn["extpin_id"]))
                else:
                    owner_item, member_ids = sb._make_junction_pins(
                        refs, tap_x, y_rail, 3, ids
                    )
                    objects.append(owner_item)
                    drop_node = {"x": tap_x, "y": y_rail, "refdes": conn["refdes"]}
                    _route_point_to_point(
                        net_name, node_item, nt_item, wire_items,
                        conn, drop_node, conn["extpin_id"], member_ids[0],
                        routing_obstacles,
                    )
                    tap_nodes.append((drop_node, member_ids[1], member_ids[2]))  # type: ignore[misc]

            # Connect consecutive taps along the rail.
            if len(taps) == 2:
                c0, tx0 = taps[0]
                c1, tx1 = taps[1]
                # Route via y_rail cleanly if needed
                p0_mid = (float(c0["x"]), y_rail)
                p1_mid = (float(c1["x"]), y_rail)
                if not any(
                    crosses_box((float(c0["x"]), float(c0["y"])), p0_mid, rectangle(b))
                    for b in routing_obstacles
                    if b["refdes"] != c0["refdes"]
                ) and not any(
                    crosses_box(p1_mid, (float(c1["x"]), float(c1["y"])), rectangle(b))
                    for b in routing_obstacles
                    if b["refdes"] != c1["refdes"]
                ):
                    path = [
                        (float(c0["x"]), float(c0["y"])),
                        p0_mid,
                        p1_mid,
                        (float(c1["x"]), float(c1["y"])),
                    ]
                    _append_wire(
                        net_name, node_item, nt_item, wire_items,
                        c0["extpin_id"], c1["extpin_id"], path,
                    )
                else:
                    _route_point_to_point(
                        net_name, node_item, nt_item, wire_items,
                        c0, c1, c0["extpin_id"], c1["extpin_id"], routing_obstacles,
                    )
            else:
                # Left end -> tap 1
                left_c = tap_nodes[0][0]
                left_ext = tap_nodes[0][1]
                mid1 = tap_nodes[1]
                _route_point_to_point(
                    net_name, node_item, nt_item, wire_items,
                    left_c, mid1[0], left_ext, mid1[1], routing_obstacles,
                )
                # Interior horizontal segments
                for i in range(1, len(tap_nodes) - 2):
                    cur_node = tap_nodes[i]
                    nxt_node = tap_nodes[i + 1]
                    _append_wire(
                        net_name, node_item, nt_item, wire_items,
                        cur_node[2], nxt_node[1],  # type: ignore[index]
                        [(cur_node[0]["x"], y_rail), (nxt_node[0]["x"], y_rail)],
                    )
                # Last interior tap -> right end
                last_mid = tap_nodes[-2]
                right_c = tap_nodes[-1][0]
                right_ext = tap_nodes[-1][1]
                _route_point_to_point(
                    net_name, node_item, nt_item, wire_items,
                    last_mid[0], right_c, last_mid[2], right_ext,  # type: ignore[index]
                    routing_obstacles,
                )

        elif net_name == "0":
            gnd_pins = [
                c for c in conns if c["refdes"] == "0" or c["refdes"].upper().startswith("GND")
            ]
            non_gnd = [c for c in conns if c not in gnd_pins]
            if gnd_pins and non_gnd:
                clusters: dict[int, list[dict[str, Any]]] = {}
                for pin in non_gnd:
                    g_idx = min(
                        range(len(gnd_pins)),
                        key=lambda idx: (gnd_pins[idx]["x"] - pin["x"]) ** 2
                        + (gnd_pins[idx]["y"] - pin["y"]) ** 2,
                    )
                    clusters.setdefault(g_idx, []).append(pin)
                for g_idx, cluster_pins in clusters.items():
                    _route_cluster_mst(
                        net_name,
                        node_item,
                        nt_item,
                        wire_items,
                        [gnd_pins[g_idx], *cluster_pins],
                        routing_obstacles,
                    )
            else:
                _route_cluster_mst(
                    net_name, node_item, nt_item, wire_items, conns, routing_obstacles
                )
        else:
            _route_cluster_mst(
                net_name, node_item, nt_item, wire_items, conns, routing_obstacles
            )

        _reposition_node_text_on_wire(nt_item, net_wires.get(net_name, []))
        links = nt_item.find("./CIITLinkComp") or nt_item.find("./CODNodeTextComp/Links")
        if links is not None:
            for wi in wire_items:
                links.append(ET.Element("Item", {"ID": wi.get("ID"), "Class": "CIITLinkComp"}))
        objects.append(nt_item)
        sb._add_placeholder(refs, nt_item)

    return {"wire_count": sum(len(v) for v in net_wires.values())}


def _symbol_visual_center_local(sym: ET.Element) -> tuple[float, float]:
    """Return the symbol's visual center in ``CIITSymbolComp``-local coordinates."""
    rect = sym.find(".//CIITSymbolBorderRect")
    if rect is None:
        return (54.0, 54.0)
    rx0 = float(rect.get("pt0X", "0"))
    ry0 = float(rect.get("pt0Y", "0"))
    rx1 = float(rect.get("pt1X", "0"))
    ry1 = float(rect.get("pt1Y", "0"))
    pts = [
        _xform_point(rect, lx, ly)
        for lx, ly in ((rx0, ry0), (rx0, ry1), (rx1, ry0), (rx1, ry1))
    ]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)


def _set_symbol_pose(
    sym_item: ET.Element,
    cx_target: float,
    cy_target: float,
    rot_deg: int,
) -> None:
    """Place a symbol so its visual center sits at ``(cx_target, cy_target)`` with ``rot_deg``."""
    sym = sym_item.find("./CIITSymbolComp")
    if sym is None:
        return
    rot = _ROTATION_MATRICES[rot_deg % 360]
    a, b = float(rot["M00"]), float(rot["M01"])
    c, d = float(rot["M10"]), float(rot["M11"])
    cx, cy = _symbol_visual_center_local(sym)
    tx = cx_target - (cx * a + cy * c)
    ty = cy_target - (cx * b + cy * d)

    if (rot_deg % 360) != 0:
        for tag, off_y in (("CIITSymTextCompName", -12), ("CIITSymTextCompValue", 12)):
            lbl = sym.find(f"./Objects/Item/{tag}")
            if lbl is not None:
                dx_s = -16.0 if (rot_deg % 360) == 180 else 22.0
                dy_s = (-28.0 if tag == "CIITSymTextCompName" else 20.0) if (rot_deg % 360) == 180 else float(off_y)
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
        for tag, off_y in (("CIITSymTextCompName", -24), ("CIITSymTextCompValue", 18)):
            lbl = sym.find(f"./Objects/Item/{tag}")
            if lbl is not None and lbl.get("Transformer-M00", "1.") != "1.":
                lbl.set("Transformer-M00", "1.")
                lbl.set("Transformer-M01", "0.")
                lbl.set("Transformer-M10", "0.")
                lbl.set("Transformer-M11", "1.")
                lbl.set("Transformer-M20", f"{cx - 12:g}")
                lbl.set("Transformer-M21", f"{cy + off_y:g}")
    for k, v in rot.items():
        sym.set(f"Transformer-{k}", v)
    sym.set("Transformer-M20", f"{round(tx):g}")
    sym.set("Transformer-M21", f"{round(ty):g}")


def _symbol_pin_offsets(sym_item: ET.Element, ports_by_id: dict[str, tuple[str, str]]) -> dict[str, tuple[float, float]]:
    """Return local (dx, dy) pin offsets relative to symbol visual center."""
    sym = sym_item.find("./CIITSymbolComp")
    out: dict[str, tuple[float, float]] = {}
    if sym is None:
        return out
    cx, cy = _symbol_visual_center_local(sym)
    for pin_sym in sym.iter("CIITPinSymbolComp"):
        pid = pin_sym.get("PortID") or ""
        pname, _ = ports_by_id.get(pid, ("", ""))
        if not pname:
            pname = _strip_asc(pin_sym.get("PinName"))
        conn = pin_sym.find(".//CIITPinConnectorComp")
        if conn is not None and pname:
            ix, iy = _xform_point(pin_sym, float(conn.get("ptCenterX", "0")), float(conn.get("ptCenterY", "0")))
            out[pname] = (ix - cx, iy - cy)
    return out


def _remove_all_gnds(root: ET.Element) -> None:
    """Remove all GND components, their symbols, ports, and node-port references."""
    _diagram, composite, elements, circuit_item = sb._find_main_diagram(root)
    objects = composite.find("./Objects")
    circuit = circuit_item.find("./CiCircuit")
    circuit_comps = circuit.find("./Components") if circuit is not None else None

    gnd_comp_ids: set[str] = set()
    gnd_sym_ids: set[str] = set()
    gnd_port_ids: set[str] = set()

    for item in list(elements):
        c = item.find("./CiComponent")
        if c is None:
            continue
        ref = _strip_asc(c.get("LocalName")).strip()
        if ref == "0" or ref.upper().startswith("GND"):
            gnd_comp_ids.add(item.get("CiID", ""))
            if c.get("SymCompID"):
                gnd_sym_ids.add(c.get("SymCompID", ""))
            for pref in c.findall("./Ports/Item"):
                if pref.get("CiID"):
                    gnd_port_ids.add(pref.get("CiID", ""))
            elements.remove(item)

    if circuit_comps is not None:
        for ch in list(circuit_comps):
            if ch.get("CiID") in gnd_comp_ids:
                circuit_comps.remove(ch)

    for item in list(elements):
        p = item.find("./CiPort")
        if p is not None and (item.get("CiID") in gnd_port_ids or p.get("Component") in gnd_comp_ids):
            gnd_port_ids.add(item.get("CiID", ""))
            elements.remove(item)

    if objects is not None:
        for obj in list(objects):
            if obj.get("ID") in gnd_sym_ids:
                objects.remove(obj)

    for item in root.iter("Item"):
        n = item.find("./CiNode")
        if n is not None:
            nports = n.find("./Ports")
            if nports is not None:
                for ch in list(nports):
                    if ch.get("CiID") in gnd_port_ids:
                        nports.remove(ch)


def _insert_local_gnds(
    root: ET.Element,
    ids: sb.IdAllocator,
    load_tmpl: Callable[[str], ET.Element] = _load_tmpl,
) -> int:
    """Place neat local GND symbols directly below each cluster of grounded pins."""
    _diagram, composite, elements, circuit_item = sb._find_main_diagram(root)
    objects = composite.find("./Objects")
    circuit = circuit_item.find("./CiCircuit")
    circuit_id = circuit_item.get("CiID", "")
    circuit_comps = circuit.find("./Components")
    nodes_el = circuit.find("./Nodes")

    node_items_by_name, _comp_map, connections, existing_boxes = _collect_symbol_pin_state(root)
    non_gnd_boxes = [
        rectangle(b)
        for b in existing_boxes
        if "width" in b and b["refdes"] != "0" and not b["refdes"].upper().startswith("GND")
    ]
    gnd_conns = [
        c for c in connections.get("0", [])
        if c["refdes"] != "0" and not c["refdes"].upper().startswith("GND")
    ]
    if not gnd_conns or "0" not in node_items_by_name:
        return 0

    node0_item = node_items_by_name["0"]
    node0_ports = node0_item.find("./CiNode/Ports")
    if node0_ports is None:
        node0_ports = ET.SubElement(node0_item.find("./CiNode"), "Ports")

    # Cluster grounded pins within 90px horizontally (and not split across top/bottom).
    sorted_pins = sorted(gnd_conns, key=lambda c: c["x"])
    clusters: list[list[dict[str, Any]]] = []
    for pin in sorted_pins:
        if (
            not clusters
            or (pin["x"] - clusters[-1][-1]["x"]) > 90.0
            or abs(pin["y"] - clusters[-1][-1]["y"]) > 180.0
        ):
            clusters.append([pin])
        else:
            clusters[-1].append(pin)

    def _gnd_clear(gx: float, gy: float) -> bool:
        gx0, gy0, gx1, gy1 = gx - 24.0, gy - 24.0, gx + 24.0, gy + 24.0
        return not any(
            gx0 < bx1 and gx1 > bx0 and gy0 < by1 and gy1 > by0
            for bx0, by0, bx1, by1 in non_gnd_boxes
        )

    created = 0
    for idx, cluster in enumerate(clusters, start=1):
        refdes = "0" if idx == 1 else f"GND{idx}"
        elem_item = load_tmpl("gnd_element.xml")
        sym_item = load_tmpl("sym_gnd.xml")
        port_item = load_tmpl("gnd_port.xml")
        sb._remap_subtree(elem_item, ids)
        sb._remap_subtree(sym_item, ids)
        sb._remap_subtree(port_item, ids)

        comp = elem_item.find("./CiComponent")
        sym = sym_item.find("./CIITSymbolComp")
        pn = port_item.find("./CiPort")
        comp.set("Circuit", circuit_id)
        comp.set("LocalName", sb._asc(refdes))
        comp.set("SymCompID", sym_item.get("ID"))
        sym.set("CiComponent", elem_item.get("CiID"))

        comp_ports = comp.find("./Ports")
        if comp_ports is None:
            comp_ports = ET.SubElement(comp, "Ports")
        else:
            sb._clear(comp_ports)
        comp_ports.append(ET.Element("Item", {"CiID": port_item.get("CiID")}))

        pn.set("Component", elem_item.get("CiID"))
        pn.set("Net", node0_item.get("CiID"))
        pn_nodes = pn.find("./Nodes")
        if pn_nodes is None:
            pn_nodes = ET.SubElement(pn, "Nodes")
        else:
            sb._clear(pn_nodes)
        pn_nodes.append(ET.Element("Item", {"CiID": node0_item.get("CiID")}))
        node0_ports.append(ET.Element("Item", {"CiID": port_item.get("CiID")}))

        for pin_sym in sym.iter("CIITPinSymbolComp"):
            pin_sym.set("PortID", port_item.get("CiID"))

        # Align GND pin (18px above visual center) right below cluster, avoiding symbol overlap.
        mean_x = sum(p["x"] for p in cluster) / len(cluster)
        max_y = max(p["y"] for p in cluster)
        min_y = min(p["y"] for p in cluster)
        gnd_x = _snap18(mean_x)
        gnd_y = _snap18(max_y + 36.0)
        if not _gnd_clear(gnd_x, gnd_y):
            candidates = [
                (_snap18(mean_x - 72.0), _snap18(min_y + 18.0)),
                (_snap18(mean_x + 72.0), _snap18(min_y + 18.0)),
                (_snap18(mean_x), _snap18(max_y + 90.0)),
                (_snap18(mean_x), _snap18(max_y + 126.0)),
            ]
            for cx_cand, cy_cand in candidates:
                if _gnd_clear(cx_cand, cy_cand):
                    gnd_x, gnd_y = cx_cand, cy_cand
                    break
        non_gnd_boxes.append((gnd_x - 24.0, gnd_y - 24.0, gnd_x + 24.0, gnd_y + 24.0))
        _set_symbol_pose(sym_item, gnd_x, gnd_y, 0)

        objects.append(sym_item)
        elements.append(elem_item)
        elements.append(port_item)
        circuit_comps.append(ET.Element("Item", {"CiID": elem_item.get("CiID")}))
        created += 1

    # Ensure circuit_item stays last in elements if needed.
    if circuit_item in elements:
        elements.remove(circuit_item)
        elements.append(circuit_item)
    return created


def _relayout_signal_flow(root: ET.Element, ids: sb.IdAllocator, split_gnd: bool = True) -> None:
    """Arrange components in textbook EE left-to-right signal-flow order."""
    if split_gnd:
        _remove_all_gnds(root)

    nodes_full, ports_by_id = _build_node_and_port_maps(root)
    nodes_by_id = {nid: name for nid, (name, _el) in nodes_full.items()}
    symbols_by_id: dict[str, ET.Element] = {}
    for item in root.iter("Item"):
        if item.find("./CIITSymbolComp") is not None and item.get("ID"):
            symbols_by_id[item.get("ID", "")] = item

    node_items, comp_map, connections, _boxes = _collect_symbol_pin_state(root)
    pos_rails, neg_rails = _classify_power_rails(root, connections)
    power_rails = set(pos_rails) | set(neg_rails)

    # Collect component records.
    comps: dict[str, dict[str, Any]] = {}
    for sym_id, (ref, comp) in comp_map.items():
        if ref == "0" or ref.upper().startswith("GND"):
            continue
        sym_item = symbols_by_id[sym_id]
        tmpl_el = comp.find(".//CiaSpiceTmpltExprt")
        tmpl = _strip_asc(tmpl_el.get("String")).lower() if tmpl_el is not None else ""
        pin_nets: dict[str, str] = {}
        for pref in comp.findall("./Ports/Item"):
            pname, nid = ports_by_id.get(pref.get("CiID", ""), ("", ""))
            if nid and nid in nodes_by_id:
                pin_nets[pname] = nodes_by_id[nid]

        ref_u = ref.upper()
        if ref_u.startswith(("XSC", "XMM", "OSC")):
            role = "instrument"
        elif ref_u.startswith("XFG") or (tmpl.startswith(("v%p", "i%p")) and any(k in tmpl for k in ("sin(", "pulse(", "ac "))):
            role = "sig_source"
        elif tmpl.startswith(("v%p", "i%p")) and " dc " in tmpl:
            role = "dc_source"
        elif len(pin_nets) >= 3 and "potentiometer" not in tmpl:
            role = "active"
        else:
            role = "passive"

        comps[ref] = {
            "refdes": ref,
            "role": role,
            "comp": comp,
            "sym_item": sym_item,
            "pin_nets": pin_nets,
            "offsets": _symbol_pin_offsets(sym_item, ports_by_id),
            "x": 360.0,
            "y": 324.0,
            "rot": 0,
        }

    # Assign topological columns to signal sources and active devices.
    sig_sources = [c for c in comps.values() if c["role"] == "sig_source"]
    dc_sources = [c for c in comps.values() if c["role"] == "dc_source"]
    actives = [c for c in comps.values() if c["role"] == "active"]
    passives = [c for c in comps.values() if c["role"] == "passive"]
    instruments = [c for c in comps.values() if c["role"] == "instrument"]

    # Build net adjacency ignoring ground and power rails.
    net_to_refs: dict[str, set[str]] = {}
    for ref, rec in comps.items():
        for net in rec["pin_nets"].values():
            if net != "0" and net not in power_rails:
                net_to_refs.setdefault(net, set()).add(ref)

    dist: dict[str, int] = {}
    queue: list[str] = []
    for s in sig_sources:
        dist[s["refdes"]] = 0
        queue.append(s["refdes"])
    while queue:
        cur = queue.pop(0)
        for net in comps[cur]["pin_nets"].values():
            if net == "0" or net in power_rails:
                continue
            for nbr in net_to_refs.get(net, ()):
                if nbr not in dist:
                    dist[nbr] = dist[cur] + 1
                    queue.append(nbr)

    actives.sort(key=lambda c: (dist.get(c["refdes"], 999), c["refdes"]))
    dc_sources.sort(key=lambda c: (0 if any(n in pos_rails for n in c["pin_nets"].values()) else 1, c["refdes"]))

    y_spine = 360.0
    for idx, c in enumerate(dc_sources):
        c["x"] = 90.0
        c["y"] = _snap18(162.0 + idx * 234.0)
        c["rot"] = 0

    for idx, c in enumerate(sig_sources):
        c["x"] = 252.0
        c["y"] = _snap18(y_spine + idx * 162.0)
        c["rot"] = 0

    active_start_x = 756.0 if sig_sources else 432.0
    for idx, c in enumerate(actives):
        c["x"] = _snap18(active_start_x + idx * 396.0)
        c["y"] = _snap18(y_spine)
        c["rot"] = 0

    # Place instruments to the right of last active stage.
    inst_x = _snap18(active_start_x + max(len(actives), 1) * 396.0 + 72.0)
    for idx, c in enumerate(instruments):
        c["x"] = inst_x
        c["y"] = _snap18(216.0 + idx * 198.0)
        c["rot"] = 0

    placed_passives: list[dict[str, Any]] = []

    # Helper to estimate anchor X/Y of a signal net from placed parts.
    def _net_anchor(net: str) -> tuple[float, float] | None:
        pts: list[tuple[float, float]] = []
        for rec in (*sig_sources, *actives, *instruments, *placed_passives):
            for pname, pnet in rec["pin_nets"].items():
                if pnet == net:
                    dx, dy = rec["offsets"].get(pname, (0.0, 0.0))
                    rot = _ROTATION_MATRICES[rec["rot"] % 360]
                    rx = dx * float(rot["M00"]) + dy * float(rot["M10"])
                    ry = dx * float(rot["M01"]) + dy * float(rot["M11"])
                    pts.append((rec["x"] + rx, rec["y"] + ry))
        if not pts:
            return None
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    # Order passives so series parts touching sources/actives place first, then intermediate/shunts.
    def _passive_priority(c: dict[str, Any]) -> tuple[int, str]:
        nets = set(c["pin_nets"].values())
        if "0" in nets or bool(nets & power_rails):
            return (2, c["refdes"])
        if any(_net_anchor(n) is not None for n in nets):
            return (0, c["refdes"])
        return (1, c["refdes"])

    # Classify & place passives based on connected nets.
    fb_slots: dict[str, int] = {}
    shunt_slots: dict[int, int] = {}
    series_slots: dict[tuple[str, str], int] = {}

    for c in sorted(passives, key=_passive_priority):
        pitems = list(c["pin_nets"].items())
        if len(pitems) != 2:
            # 3-pin pot etc.
            c["x"] = _snap18(active_start_x - 180.0)
            c["y"] = _snap18(y_spine)
            placed_passives.append(c)
            continue
        (p1, n1), (p2, n2) = pitems

        # 1. Check if shunt to GND
        if n1 == "0" or n2 == "0":
            sig_net = n2 if n1 == "0" else n1
            sig_pin = p2 if n1 == "0" else p1
            anc = _net_anchor(sig_net)
            ax, ay = anc if anc else (active_start_x - 180.0, y_spine)
            # Keep shunts clear to the left of any active device whose input they touch.
            for a in actives:
                if sig_net in set(a["pin_nets"].values()) and abs(ax - a["x"]) < 90.0:
                    ax = min(ax, a["x"] - 108.0)
            bucket = int(round(ax / 126.0))
            slot = shunt_slots.get(bucket, 0)
            shunt_slots[bucket] = slot + 1
            c["x"] = _snap18(ax + (slot * 126.0 if slot % 2 == 0 else -slot * 126.0))
            c["y"] = _snap18(max(ay + 108.0, y_spine + 126.0))
            x1 = c["offsets"].get(p1, (-18.0, 0.0))[0]
            x2 = c["offsets"].get(p2, (18.0, 0.0))[0]
            if sig_pin == p1:
                c["rot"] = 90 if x1 < x2 else 270
            else:
                c["rot"] = 90 if x2 < x1 else 270
            placed_passives.append(c)
            continue

        # 2. Check if pull-up / pull-down to power rail
        if n1 in power_rails or n2 in power_rails:
            is_pos = (n1 in pos_rails) or (n2 in pos_rails)
            rail_pin = p1 if n1 in power_rails else p2
            sig_net = n2 if n1 in power_rails else n1
            anc = _net_anchor(sig_net)
            ax, ay = anc if anc else (active_start_x, y_spine)
            c["x"] = _snap18(ax)
            c["y"] = _snap18(ay - 126.0 if is_pos else ay + 126.0)
            x1 = c["offsets"].get(p1, (-18.0, 0.0))[0]
            x2 = c["offsets"].get(p2, (18.0, 0.0))[0]
            if is_pos:
                c["rot"] = 90 if (rail_pin == p1 and x1 < x2) or (rail_pin == p2 and x2 < x1) else 270
            else:
                c["rot"] = 270 if (rail_pin == p1 and x1 < x2) or (rail_pin == p2 and x2 < x1) else 90
            placed_passives.append(c)
            continue

        # 3. Check if feedback across (or spanning above) an active device
        fb_host = None
        for a in actives:
            anets = set(a["pin_nets"].values()) - {"0"} - power_rails
            if n1 in anets and n2 in anets:
                fb_host = a
                break
        a1 = _net_anchor(n1)
        a2 = _net_anchor(n2)
        if fb_host is None and a1 and a2:
            lo_x, hi_x = min(a1[0], a2[0]), max(a1[0], a2[0])
            for a in actives:
                if lo_x < a["x"] < hi_x:
                    fb_host = a
                    break
        if fb_host is not None:
            hname = fb_host["refdes"]
            slot = fb_slots.get(hname, 0)
            fb_slots[hname] = slot + 1
            c["x"] = _snap18((a1[0] + a2[0]) / 2.0) if (a1 and a2) else _snap18(fb_host["x"])
            c["y"] = _snap18(fb_host["y"] - 144.0 - slot * 72.0)
            if a1 and a2 and a1[0] > a2[0]:
                c["rot"] = 180
            else:
                c["rot"] = 0
            placed_passives.append(c)
            continue

        # 4. Series passive between two signal nets
        pair_key = tuple(sorted((n1, n2)))
        slot = series_slots.get(pair_key, 0)
        series_slots[pair_key] = slot + 1
        if a1 and a2:
            c["x"] = _snap18((a1[0] + a2[0]) / 2.0)
            c["y"] = _snap18((a1[1] + a2[1]) / 2.0 + slot * 90.0)
            c["rot"] = 180 if a1[0] > a2[0] else 0
        elif a1 or a2:
            ax, ay = a1 or a2  # type: ignore[misc]
            c["x"] = _snap18(ax - 162.0 if a2 and not a1 else ax + 162.0)
            c["y"] = _snap18(ay + slot * 90.0)
            c["rot"] = 180 if (a2 and not a1 and n1 != list(c["pin_nets"].values())[0]) else 0
        placed_passives.append(c)

    # Apply poses, then de-overlap non-GND components cleanly.
    all_placed = [*dc_sources, *sig_sources, *actives, *passives, *instruments]
    for c in all_placed:
        _set_symbol_pose(c["sym_item"], c["x"], c["y"], c["rot"])

    # Gentle de-overlap pass using real symbol_obstacle_box.
    for _pass in range(6):
        moved = False
        boxes: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for c in all_placed:
            sym = c["sym_item"].find("./CIITSymbolComp")
            b = component_placement.symbol_obstacle_box(c["refdes"], sym, [], pad_x=14.0, pad_y=18.0)
            boxes.append((c, b))
        for i in range(len(boxes)):
            c1, b1 = boxes[i]
            if "width" not in b1:
                continue
            for j in range(i + 1, len(boxes)):
                c2, b2 = boxes[j]
                if "width" not in b2:
                    continue
                if (
                    b1["x"] < b2["x"] + b2["width"]
                    and b1["x"] + b1["width"] > b2["x"]
                    and b1["y"] < b2["y"] + b2["height"]
                    and b1["y"] + b1["height"] > b2["y"]
                ):
                    # Push the later / passive / instrument item down or right on 18px grid.
                    target = c2 if c2["role"] in {"passive", "instrument"} else c1
                    target["y"] = _snap18(target["y"] + 90.0)
                    _set_symbol_pose(target["sym_item"], target["x"], target["y"], target["rot"])
                    moved = True
                    break
            if moved:
                break
        if not moved:
            break

    if split_gnd:
        _insert_local_gnds(root, ids, load_tmpl=_load_tmpl)


def beautify_schematic(
    ms14_path: str,
    output_ms14: str | None = None,
    mode: str = "full",
    split_gnd: bool = True,
    render_image: str | None = None,
    overwrite: bool = False,
    client: Any = None,
    codec: Ms14Codec | None = None,
) -> dict[str, Any]:
    """Beautify an existing .ms14 schematic while guaranteeing 100% identical connectivity.

    Modes:
      - ``"full"`` (default): Re-lays out components in textbook left-to-right signal
        flow (DC supplies left, signal inputs left, active stages along spine, feedback
        above, shunt resistors rotated vertically with upright labels, local GND drops,
        instruments right), then rebuilds all wires with power rails & Manhattan MST.
      - ``"reroute_only"``: Keeps every component at its current position and cleanly
        rebuilds all wires, T-junctions, power rails, and node labels (eliminates
        stray red dots and symbol-crossing wires).
    """
    t0 = time.perf_counter()
    mode_norm = mode.strip().lower()
    if mode_norm not in {"full", "reroute_only"}:
        raise ValueError("mode must be 'full' or 'reroute_only'")

    src = Path(ms14_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f".ms14 file not found: {src}")
    dest = (
        Path(output_ms14).expanduser().resolve()
        if output_ms14
        else (src if overwrite else src.with_name(f"{src.stem}_beautified.ms14"))
    )
    if dest.suffix.lower() != ".ms14":
        raise ValueError("output_ms14 must end with .ms14")
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {dest} (pass overwrite=True)")
    dest.parent.mkdir(parents=True, exist_ok=True)

    img_path = Path(render_image).expanduser().resolve() if render_image else None
    if img_path is not None and img_path.exists() and not overwrite:
        raise FileExistsError(f"Image already exists: {img_path}")

    active_codec = codec or Ms14Codec()
    with tempfile.TemporaryDirectory(prefix="ms14_beauty_") as tmp:
        xml_tmp = Path(tmp) / "design.xml"
        active_codec.decode(str(src), str(xml_tmp))
        tree = parse_native_xml(xml_tmp)
        root = tree.getroot()

        before_conn = _snapshot_connectivity(root)
        before_metrics = _measure_visual_quality(root)

        ids = sb.IdAllocator()
        # Seed IdAllocator past all existing numeric IDs in the document.
        max_id = 900_000_000
        for el in root.iter():
            for attr in ("ID", "CiID"):
                val = el.get(attr)
                if val and val.isdigit():
                    max_id = max(max_id, int(val))
        ids._counter = itertools.count(max_id + 100)

        if mode_norm == "full":
            _relayout_signal_flow(root, ids, split_gnd=split_gnd)

        # Ensure generous top/left margins BEFORE routing so power buses have room above.
        _n, _c, _conns, pre_boxes = _collect_symbol_pin_state(root)
        valid_pre = [b for b in pre_boxes if "width" in b]
        if valid_pre:
            min_x = min(b["x"] for b in valid_pre)
            min_y = min(b["y"] for b in valid_pre)
            dx = _snap18(max(0.0, 90.0 - min_x)) if min_x < 90.0 else 0.0
            dy = _snap18(max(0.0, 126.0 - min_y)) if min_y < 126.0 else 0.0
            if dx or dy:
                for item in root.iter("Item"):
                    sym = item.find("./CIITSymbolComp")
                    if sym is not None:
                        sym.set("Transformer-M20", f"{float(sym.get('Transformer-M20', '0')) + dx:g}")
                        sym.set("Transformer-M21", f"{float(sym.get('Transformer-M21', '0')) + dy:g}")

        route_all_nets_clean(root, ids, load_tmpl=_load_tmpl)

        # Tighten DesignSheet & WorkArea around the final layout with clean margin.
        _n, _c, _conns, final_boxes = _collect_symbol_pin_state(root)
        valid_boxes = [b for b in final_boxes if "width" in b]
        if valid_boxes:
            max_x = max(b["x"] + b["width"] for b in valid_boxes) + 144.0
            max_y = max(b["y"] + b["height"] for b in valid_boxes) + 144.0
            w_in = max(11.0, math.ceil(max_x / 96.0))
            h_in = max(8.5, math.ceil(max_y / 96.0))
            w_px, h_px = w_in * 96.0, h_in * 96.0
            for tag in root.iter("DesignSheet"):
                tag.set("Width", f"{w_px:g}")
                tag.set("Height", f"{h_px:g}")
            for tag in root.iter("WorkArea"):
                tag.set("Right", f"{w_px:g}")
                tag.set("Bottom", f"{h_px:g}")

        after_conn = _snapshot_connectivity(root)
        if before_conn != after_conn:
            raise RuntimeError(
                "Beautifier connectivity verification failed: pin-to-net map changed"
            )
        after_metrics = _measure_visual_quality(root)

        for node in root.iter():
            if node.text is not None and not node.text.strip():
                node.text = None
            if node.tail is not None and not node.tail.strip():
                node.tail = None

        write_native_xml(tree, xml_tmp)
        active_codec.encode(str(xml_tmp), str(dest))

    if img_path is not None:
        if client is None:
            raise RuntimeError("Multisim COM client is required for render_image")
        client.open_circuit(str(dest))
        client.get_circuit_image(str(img_path), 0)

    return {
        "success": True,
        "mode": mode_norm,
        "source_ms14": str(src),
        "output_ms14": str(dest),
        "image": str(img_path) if img_path else None,
        "connectivity_verified": True,
        "before_metrics": before_metrics,
        "after_metrics": after_metrics,
        "elapsed_sec": round(time.perf_counter() - t0, 3),
    }
