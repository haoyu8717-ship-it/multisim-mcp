"""End-to-end tests for the daily-workflow upgrades in multisim-mcp."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from multisim_mcp import component_placement
from multisim_mcp.ascii_paths import ascii_input_path, ascii_output_path, is_ascii_path
from multisim_mcp.ms14_ops import (
    _sanitize_ewb_spice_units,
    export_ms14_spice,
    simulate_ms14,
    update_component_params,
)
from multisim_mcp.parts_builder import build_schematic_from_parts, list_part_templates
from multisim_mcp.schematic_beautifier import beautify_schematic
from multisim_mcp.schematic_builder import IdAllocator, _make_junction_pins
from multisim_mcp.native_xml import parse_native_xml


class DailyUpgradesTest(unittest.TestCase):
    def test_ascii_path_bridge_roundtrip_with_chinese_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cn_dir = Path(tmp) / "中文电路测试"
            cn_dir.mkdir(parents=True, exist_ok=True)
            target = cn_dir / "反相放大器.txt"
            self.assertFalse(is_ascii_path(target))

            with ascii_output_path(target) as safe_out:
                self.assertTrue(is_ascii_path(safe_out))
                safe_out.write_text("hello multisim", encoding="utf-8")

            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8"), "hello multisim")

            with ascii_input_path(target) as safe_in:
                self.assertTrue(is_ascii_path(safe_in))
                self.assertEqual(safe_in.read_text(encoding="utf-8"), "hello multisim")

    def test_rotated_component_bbox_uses_row_vector_transform(self) -> None:
        # 90 deg rotation in Multisim row-vector convention: M00=0, M01=1, M10=-1, M11=0
        # Local connector (36, 54) at origin (100, 200) -> gx = 100 - 54 = 46, gy = 200 + 36 = 236
        xml = """
        <Item>
          <CiComponent LocalName="&amp;ASCR1" SymCompID="S1"/>
          <Item ID="S1" Class="CIITSymbolComp">
            <CIITSymbolComp Transformer-M00="0." Transformer-M01="1." Transformer-M10="-1." Transformer-M11="0." Transformer-M20="100" Transformer-M21="200">
              <Objects>
                <Item Class="CIITPinSymbolComp">
                  <CIITPinSymbolComp>
                    <Objects>
                      <Item ID="C1" Class="CIITPinConnectorComp">
                        <CIITPinConnectorComp ptCenterX="36" ptCenterY="54"/>
                      </Item>
                    </Objects>
                  </CIITPinSymbolComp>
                </Item>
              </Objects>
            </CIITSymbolComp>
          </Item>
        </Item>
        """
        root = ET.fromstring(xml)
        placed = component_placement.collect_placement(root)
        self.assertIn("R1", placed)
        self.assertEqual(placed["R1"]["pin_points"], [(46.0, 236.0)])

    def test_part_templates_include_promoted_real_components(self) -> None:
        catalog = list_part_templates()
        templates = catalog["templates"]
        for expected in ("opamp741", "lm393", "q2n2222a", "q2n3904", "q2n3906", "d1n4148", "d1n4001", "pot", "scope_tk", "xmm"):
            self.assertIn(expected, templates)
            self.assertGreater(len(templates[expected]["ports"]), 0)

    def test_parts_builder_update_and_simulate_chinese_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cn_dir = Path(tmp) / "中文工程目录"
            ms14_path = cn_dir / "反相比例放大.ms14"
            parts = [
                {"refdes": "VCC", "kind": "vdc", "value": "12", "pins": {"+": "VCC", "-": "0"}, "x": 72, "y": 144},
                {"refdes": "VEE", "kind": "vdc", "value": "12", "pins": {"+": "0", "-": "VEE"}, "x": 72, "y": 324},
                {"refdes": "VIN", "kind": "v", "ac_vpk": "0.5", "ac_freq": "1k", "pins": {"+": "IN", "-": "0"}, "x": 216, "y": 234},
                {"refdes": "R1", "kind": "r", "value": "10k", "pins": {"1": "IN", "2": "INV"}, "x": 378, "y": 234},
                {"refdes": "RF", "kind": "r", "value": "100k", "pins": {"1": "INV", "2": "OUT"}, "x": 540, "y": 126},
                {"refdes": "RP", "kind": "r", "value": "9.1k", "rotation": 90, "pins": {"1": "NONINV", "2": "0"}, "x": 396, "y": 396},
                {"refdes": "U1", "kind": "uA741", "pins": {"IN+": "NONINV", "IN-": "INV", "VS+": "VCC", "VS-": "VEE", "OUT": "OUT"}, "x": 540, "y": 252},
                {"refdes": "R_POT", "kind": "pot", "value": "10k", "pot_pct": 25, "pins": {"1": "OUT", "2": "TAP", "3": "0"}, "x": 756, "y": 252},
                {"refdes": "XMM1", "kind": "xmm", "pins": {"1": "TAP", "2": "0"}, "x": 918, "y": 180},
                {"refdes": "XSC1", "kind": "scope_tk", "pins": {"1": "IN", "2": "OUT", "7": "0"}, "x": 918, "y": 360},
            ]
            res = build_schematic_from_parts(parts, str(ms14_path), auto_gnd=True, verify_spice=True)
            self.assertTrue(res["success"])
            self.assertTrue(ms14_path.is_file())
            self.assertTrue(res["grounded"])
            self.assertEqual(res["dangling_single_pin_nets"], [])
            self.assertEqual(res["overlap_count"], 0)
            self.assertEqual(res["spice_warnings"], [])

            # Simulate generated inverting amplifier (gain = -10, Vin = 1 Vpp -> Vout ~ 10 Vpp, TAP at 25% -> ~2.5 Vpp)
            sim = simulate_ms14(str(ms14_path), analysis="tran", nodes=["IN", "OUT", "TAP"], stop_time="4m", max_points=200)
            self.assertTrue(sim["success"], sim)
            self.assertAlmostEqual(sim["measurements"]["IN"]["v_pp"], 1.0, delta=0.05)
            self.assertAlmostEqual(sim["measurements"]["OUT"]["v_pp"], 10.0, delta=0.4)
            # Note: pot wiper port 2 has R1(1-2)=25% from port 1(OUT), so TAP = 75% of OUT ~ 7.5Vpp
            self.assertGreater(sim["measurements"]["TAP"]["v_pp"], 1.0)

            # Update RF -> 50k and pot_pct -> 50% offline and verify SPICE + simulation reflect changes
            mod_path = cn_dir / "反相比例放大_改参.ms14"
            upd = update_component_params(
                str(ms14_path),
                {"RF": {"value": "50k"}, "R_POT": {"pot_pct": 50}},
                output_ms14=str(mod_path),
            )
            self.assertEqual(upd["missing_refdes"], [])
            self.assertTrue(mod_path.is_file())

            sp = export_ms14_spice(str(mod_path))
            self.assertIn("50000", sp["netlist"])
            sim2 = simulate_ms14(str(mod_path), analysis="tran", nodes=["IN", "OUT", "TAP"], stop_time="4m", max_points=200)
            self.assertTrue(sim2["success"], sim2)
            self.assertAlmostEqual(sim2["measurements"]["OUT"]["v_pp"], 5.0, delta=0.3)

    def test_parts_builder_rc_ac_sweep_and_cutoff_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ms14_path = Path(tmp) / "rc_lpf.ms14"
            # fc = 1 / (2 * pi * 1k * 100n) = 1591.5 Hz
            parts = [
                {"refdes": "VIN", "kind": "v", "ac_vpk": "1", "ac_freq": "1k", "ac_mag": "1", "pins": {"+": "IN", "-": "0"}},
                {"refdes": "R1", "kind": "r", "value": "1k", "pins": {"1": "IN", "2": "OUT"}},
                {"refdes": "C1", "kind": "c", "value": "100n", "rotation": 90, "pins": {"1": "OUT", "2": "0"}},
            ]
            res = build_schematic_from_parts(parts, str(ms14_path), auto_gnd=True, verify_spice=True)
            self.assertTrue(res["success"])
            self.assertEqual(res["overlap_count"], 0)
            self.assertEqual(res["spice_warnings"], [])

            ac = simulate_ms14(str(ms14_path), analysis="ac", nodes=["OUT"], f_start=10.0, f_stop=100000.0, points_per_decade=25)
            self.assertTrue(ac["success"], ac)
            f_3db = ac["measurements"]["OUT"]["f_high_3db_hz"]
            self.assertAlmostEqual(f_3db, 1591.5, delta=200.0)

    def test_sanitize_ewb_spice_units_preserves_femto_and_strips_ewb_units(self) -> None:
        raw = (
            "* comment 1.5e-5A should stay\n"
            "IEE 10 4 DC 1.516e-005A\n"
            "R6 11 0 100Kohm\n"
            ".MODEL D1 D (Vj=750mV Cjo=0F Tt=0s Cjs=10f)\n"
        )
        cleaned = _sanitize_ewb_spice_units(raw)
        self.assertIn("* comment 1.5e-5A should stay", cleaned)
        self.assertIn("IEE 10 4 DC 1.516e-005", cleaned)
        self.assertNotIn("1.516e-005A", cleaned)
        self.assertIn("R6 11 0 100K", cleaned)
        self.assertIn("Vj=750m ", cleaned)
        self.assertIn("Cjo=0 ", cleaned)
        self.assertIn("Tt=0 ", cleaned)
        self.assertIn("Cjs=10f", cleaned)

    def test_simulate_existing_exp5_vco_ms14(self) -> None:
        vco = Path(r"C:\MultisimMcp\work\exp5_vco\VCO_Part1_Square_Triangle_Generator.ms14")
        if not vco.is_file():
            self.skipTest("exp5_vco fixture not present")
        sim = simulate_ms14(str(vco), analysis="tran", nodes=["UC", "UO3"], stop_time="10m", uic=True, max_points=250)
        self.assertTrue(sim["success"], sim)
        self.assertGreater(sim["measurements"]["UC"]["v_max"], 5.5)
        self.assertGreater(sim["measurements"]["UO3"]["v_max"], 5.0)

    def test_make_junction_pins_has_no_stray_offset(self) -> None:
        refs = ET.Element("ReferencedComponents")
        owner_item, member_ids = _make_junction_pins(refs, 252, 360, 3, IdAllocator())
        self.assertEqual(len(member_ids), 3)
        owner = owner_item.find("./CODPinComp")
        self.assertEqual(owner.get("CenterX"), "252")
        self.assertEqual(owner.get("CenterY"), "360")
        self.assertEqual(owner.get("Transformer-M20"), "0.")
        self.assertEqual(owner.get("Transformer-M21"), "0.")

    def test_symbol_obstacle_box_protects_full_scope_body(self) -> None:
        sym_root = parse_native_xml(r"C:\MultisimMcp\component-pack\sym_scope_tk.xml").getroot()
        sym = sym_root.find("./CIITSymbolComp")
        box = component_placement.symbol_obstacle_box("XSC1", sym, [(117.0, 135.0)])
        self.assertGreaterEqual(box["width"], 150.0)
        self.assertGreaterEqual(box["height"], 100.0)

    def test_beautify_schematic_full_and_reroute_preserve_connectivity_and_fix_dots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Test full signal-flow beautify on exp3/04_bandpass.ms14 if present
            bp = Path(r"C:\MultisimMcp\work\exp3\04_bandpass.ms14")
            if bp.is_file():
                out_bp = Path(tmp) / "bp_beautified.ms14"
                res_bp = beautify_schematic(str(bp), output_ms14=str(out_bp), mode="full", split_gnd=True)
                self.assertTrue(res_bp["success"])
                self.assertTrue(res_bp["connectivity_verified"])
                self.assertEqual(res_bp["after_metrics"]["stray_junction_dots"], 0)
                self.assertEqual(res_bp["after_metrics"]["symbol_wire_collisions"], 0)
                self.assertLessEqual(res_bp["after_metrics"]["wire_crossings"], res_bp["before_metrics"]["wire_crossings"])

            # 2. Test reroute_only on exp5_vco VCO_Part1 (fixes stray dots & collisions, preserves VCO sim)
            vco = Path(r"C:\MultisimMcp\work\exp5_vco\VCO_Part1_Square_Triangle_Generator.ms14")
            if vco.is_file():
                out_vco = Path(tmp) / "vco_rerouted.ms14"
                res_vco = beautify_schematic(str(vco), output_ms14=str(out_vco), mode="reroute_only")
                self.assertTrue(res_vco["success"])
                self.assertTrue(res_vco["connectivity_verified"])
                self.assertEqual(res_vco["after_metrics"]["stray_junction_dots"], 0)
                self.assertLessEqual(
                    res_vco["after_metrics"]["symbol_wire_collisions"],
                    res_vco["before_metrics"]["symbol_wire_collisions"],
                )
                sim = simulate_ms14(str(out_vco), analysis="tran", nodes=["UO2", "UO3"], stop_time="10m", uic=True, max_points=150)
                self.assertTrue(sim["success"], sim)
                self.assertGreater(sim["measurements"]["UO3"]["v_pp"], 8.0)


if __name__ == "__main__":
    unittest.main()
