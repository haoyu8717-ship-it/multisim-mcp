---
name: multisim-automation
description: >-
  Intelligent NI Multisim 14.3 circuit assistant for schematic image recognition, fast native .ms14 modeling, interactive simulation feedback correction, and deep SPICE/COM verification. Always use this skill whenever the user asks to draw, build, recognize, modify, simulate, or debug circuits in NI Multisim or SPICE. Enforces a 3-Mode Progressive Workflow (Mode A Fast Modeling by default -> Mode B Simulation Feedback & Iterative Correction -> Mode C On-Demand Deep Diagnosis) and strict tool priority: MCP/COM Direct Operation > SPICE/Netlist Generation > GUI Automation.
---

# Multisim Intelligent Circuit Assistant (`multisim-automation`)

## 1. Core Positioning & Tool Priority (核心定位与执行优先级)

This skill configures Antigravity as an **intelligent NI Multisim 14.3 circuit assistant** capable of recognizing schematic images, rapidly generating editable `.ms14` schematics, diagnosing user simulation feedback, and evolving the automation toolset when defects are discovered.

### Tool Execution Priority
1. **Priority 1 — MCP / COM Direct Operation (`multisim` MCP Server / 32-bit COM API)**
   - For real-component schematics (uA741, LM358/LM324AJ, LM393, 2N2222A, 2N3904, 2N3906, 1N4148, 1N4001, Zener, POT with `pot_pct`, `XMM`, `scope_tk`, rotation, and auto local `GND`), prefer **`create_schematic_from_parts`**; for pure SPICE netlists, use **`create_schematic_from_netlist`**.
   - To clean up messy wiring or re-arrange any `.ms14` in textbook signal-flow order (with dedicated power buses, vertical shunt parts, local GND drops, and zero stray red dots), call **`beautify_schematic`** (`mode="full"` or `mode="reroute_only"`).
   - To capture any missing part from local Multisim `.ms14` files/samples, call **`extract_component_template`**.
   - To batch-tune parameters (R/C/L, `pot_pct`, DC/SIN/PULSE sources, Zener `BV`) without COM overhead, use **`update_component_params`**.
   - For fast (<0.5s) closed-loop simulation directly on any `.ms14` file, use **`simulate_ms14`** (default `backend="ngspice"`) or **`export_ms14_spice`**; use `simulate_ms14(backend="multisim")` or `run_spice_netlist` when Multisim native COM solver is explicitly needed.
   - **Zero mouse clicks, zero screenshot OCR for component search, zero GUI menu navigation.**
2. **Priority 2 — SPICE / Netlist Generation + `ngspice` Pre-Check + `.ms14` XML Patching (`multisim-spice`)**
   - When designing custom semiconductor `.model` circuits or cross-checking netlists, use `check.ps1` (`ngspice 46`) and `patch-ms14.ps1`.
3. **Priority 3 — GUI Automation / Computer Use (Last Resort Only)**
   - **ONLY** use GUI automation when a specific step has no COM or `.ms14` XML representation.

---

## 2. Three-Stage Operating Modes & Decision Matrix (三阶段工作模式与决策规则)

### Automated Decision Matrix (自动化决策规则)

| User Intent / Trigger | Active Mode | Default Execution Scope | Do NOT Do By Default |
|---|---|---|---|
| **"Build / draw this circuit"** or **provides a schematic image** | **Mode A: Fast Modeling (快速建模 — 默认)** | Recognize image/specs $\rightarrow$ query only needed parts $\rightarrow$ `create_schematic_from_netlist(..., verify=True)` $\rightarrow$ check dangling pins/nets/overlaps $\rightarrow$ deliver `.ms14` + `.png` preview + concise check & timing summary | **Do NOT run transient/AC/DC simulations**; **do NOT generate lengthy HTML/Markdown experiment reports** |
| **"Simulate this"** or **"Run transient / AC sweep"** | **Mode A + Targeted Simulation** | Open or build `.ms14` $\rightarrow$ run the requested analysis (`run_transient`, `run_ac_sweep`, `run_dc_operating_point`, or `run_spice_netlist`) $\rightarrow$ return key numerical results | Do NOT run unrequested sweeps or full multi-page reports unless asked |
| **User provides simulation waveforms, screenshots, data, or error messages** | **Mode B: Simulation Feedback & Iterative Correction (仿真反馈与迭代修正)** | Analyze feedback $\rightarrow$ classify root cause across 5 categories $\rightarrow$ apply targeted fix (`set_rlc_value`, `set_component_positions`, or generate revised `.ms14` without overwriting original) $\rightarrow$ re-verify topology & parameters | Do NOT ask the user to re-describe the entire circuit; do NOT blindly blame only the schematic |
| **User explicitly requests deep analysis, full automated validation, or complex debugging** | **Mode C: Deep Diagnosis & Verification (深度诊断与验证)** | Run on-demand Multisim SPICE + `ngspice` cross-verification (`check.ps1`), `diagnose_design`, `evaluate_design_patch`, `run_verified_circuit_experiment`, theoretical vs. measured comparison, and full report | Do NOT run every tool indiscriminately; select the highest-value checks for the problem |

---

### Mode A: Fast Modeling (快速建模 — 默认模式)

When the user provides a circuit diagram image or asks to construct a circuit:
1. **Recognize & Parse**: Identify all components, values/parameters, pin polarities (e.g., op-amp `-IN` vs `+IN`, diode anode/cathode, BJT `C B E`, supply rails), and node connections.
2. **Targeted Component Lookup**:
   - Check in-memory template carriers first (`R`, `C`, `L`, `V`, `VAC`, `VPULSE`, `I`, `D`, `Q`/`NPN`/`PNP`, `M`/`NMOS`/`PMOS`, `OPAMP`, `555`, `74LS74`, logic gates).
   - Query `search_master_database_components` **only** for specific part numbers needed by the current circuit; never re-scan the entire database.
3. **Generate `.ms14` & Auto-Route**:
   - Call `create_schematic_from_netlist(netlist=..., output_ms14=..., image_path=..., verify=True)`.
   - Uses in-memory cached XML templates (`_TEMPLATE_CACHE`) and obstacle-avoiding orthogonal routing.
4. **Automatic Structural & Pin Inspection**:
   - Inspect `structural_check_summary` returned by `create_schematic_from_netlist`:
     - `grounded`: Confirm node `0` is present.
     - `dangling_single_pin_nets`: Detect any floating/unconnected pins.
     - `missing_components` / `missing_nets`: Verify COM round-trip netlist (`ExportNetlist`) matches all expected nodes and components.
     - `overlap_count` & `layout_status`: Ensure zero symbol overlaps.
   - **Proactive Alert Rule**: If any structural flaw exists (e.g., missing ground, floating op-amp input, shorted source, or unmodeled pin), **immediately alert the user before/upon delivery** rather than silently delivering a broken schematic.
5. **Fast Delivery**:
   - Provide:
     1. Clickable `.ms14` project link;
     2. Schematic preview image (`schematic.png`);
     3. Concise structural check summary (`overall_ok`, component count, net count, dangling pins = 0, overlaps = 0);
     4. Stage timing breakdown (`stage_timings_sec`), explicitly distinguishing `com_cold_init_sec` (first-time session startup) from `daily_warm_task_sec` (actual modeling time).

---

### Mode B: Simulation Feedback & Iterative Correction (仿真反馈与迭代修正)

When the user runs a simulation themselves and provides waveform screenshots, error messages, meter readings, or text descriptions:
1. **Analyze Feedback in Context**: Compare the user's observation against the original schematic image, current `.ms14` netlist (`report_netlist` / `enum_components`), and theoretical expectation without asking the user to re-explain the circuit from scratch.
2. **5-Dimensional Root-Cause Classification**:
   - **(1) Circuit Wiring / Pin Orientation Error (电路连接或引脚极性错误)**: e.g., op-amp `+IN` and `-IN` swapped (causing positive feedback saturation instead of linear gain), `VEE` supply polarity reversed, ground node missing, or bypass/coupling node miswired.
   - **(2) Component Parameter / Unit Error (元件参数或单位错误)**: e.g., SPICE `M` ($10^{-3}$) vs `MEG` ($10^6$), AC source amplitude `Vpk` vs `Vrms`, or wrong resistor ratio.
   - **(3) Model Compatibility / Ideal vs. Real Limits (模型兼容性或真实器件限制)**: e.g., virtual 3-terminal `OPAMP` clipping at $\pm 12\text{ V}$ internal compliance, real op-amp slew-rate/GBW roll-off (`LM358` at $1\text{ kHz}$, $G=-10$ yielding $-9.805$ and $174.16^\circ$ phase), or diode forward drop.
   - **(4) Simulation / Instrument Settings (仿真设置或测量方式问题)**: e.g., transient `stop_time` too short to pass initial RC charging transient, `max_time_step` too coarse causing triangular sine waves, oscilloscope AC vs. DC coupling, or probing the wrong node name.
   - **(5) Schematic Recognition Ambiguity (原图识别偏差)**: e.g., blurred label `10k` vs `100k` or junction dot vs. wire crossing in the source image.
3. **Targeted Fix & File Protection**:
   - Protect the user's existing `.ms14` file! For small RLC tweaks, either save to a new revision file (`*_rev2.ms14`) or back up before modifying (`set_rlc_value` + `save_circuit`, `set_component_positions`, or `evaluate_design_patch`).
   - Re-verify topology and parameters after applying the fix.

---

### Mode C: Deep Diagnosis & Verification (深度诊断与验证 — 按需触发)

Enable the full diagnostic and multi-engine verification pipeline **ONLY** when:
- The user explicitly requests simulation, waveform plots, Bode analysis, or a formal experiment report;
- A complex circuit fails to converge or exhibits subtle behavior that Mode B static inspection cannot resolve;
- A tool or template modification requires end-to-end regression verification.

**Available Deep Tools (Select Only What Is Needed)**:
- **Native Multisim COM Simulation**: `run_dc_operating_point`, `run_ac_sweep`, `run_transient`, `run_spice_netlist`.
- **Independent `ngspice 46` Cross-Validation**: `C:\MultisimMcp\multisim-spice\scripts\check.ps1` (`< 0.3s` batch verification).
- **Automated Diagnosis & Optimization**: `diagnose_design`, `evaluate_design_patch`, `optimize_design`, `run_verified_circuit_experiment`.

---

## 3. Daily Efficiency & Timing Telemetry Rules (日常效率优化规则)

1. **Reuse Loaded Environments**: Keep the Multisim COM session and Master Database index warm in memory (`_COM_SESSION_WARM`, `_MASTER_DB_INDEX`, `_TEMPLATE_CACHE`). Do not disconnect/reconnect COM between consecutive steps.
2. **Never Re-Scan or Rebuild Unnecessarily**: Query only unknown components; never rebuild the 38,845-part database or re-generate already verified projects.
3. **Separate Cold Init from Warm Task Time**:
   - Always report `stage_timings_sec` from `create_schematic_from_netlist`:
     - `com_cold_init_sec`: One-time Multisim COM process attachment (only on first call).
     - `netlist_parse_validate_sec`: SPICE syntax & source validation.
     - `xml_schematic_build_sec`: Component placement, parameter injection, and obstacle-avoiding wire routing (`stage_timings_ms`).
     - `ms14_compile_encode_sec`: Encoding XML into binary `.ms14`.
     - `com_open_and_enumerate_sec`: Opening `.ms14` in Multisim COM and enumerating components/IO.
     - `topology_and_pin_check_sec`: Exporting round-trip SPICE netlist from Multisim COM and checking every pin/net/ground/overlap.
     - `image_render_sec`: Exporting `schematic.png`.
     - `daily_warm_task_sec`: Total time excluding one-time cold COM startup (target: **1.5 – 2.5 seconds** for typical analog/digital circuits).

---

## 4. Tool Defect Fix & Continuous Evolution Protocol (工具问题修复与演进流程)

Whenever a user task or feedback reveals a defect in component templates, pin mappings, label rendering, auto-routing, or parameter configuration:
1. **Determine Scope**: Check whether the issue is a **single-circuit mistake** (fix the netlist/project) or a **systemic tool defect** (fix the underlying MCP module in `C:\MultisimMcp\multisim-mcp\mcp_server\multisim_mcp\`).
2. **Backup Before Editing**: Save a timestamped backup of any core module (`schematic_builder.py`, `linear_reference.py`, `server.py`, `component_placement.py`) before modifying it.
3. **Minimal Targeted Fix**: Fix the specific template/pin/parser logic without breaking existing MCP tools or historical projects.
4. **Verify With Simple Cases**: Run a quick verification test to confirm the fix works on both the current circuit and baseline templates.
5. **Report Clearly**: State the root cause, the exact file/lines modified, and before/after verification results.

---

## 5. Local Environment & Toolchain Reference (本机固化路径)

> **TRANSPARENT NON-ASCII PATH BRIDGE**: `multisim-mcp` now transparently stages non-ASCII paths (including `C:\Users\<YourName>\Desktop\...`) through `C:\MultisimMcp\work\.ascii_bridge\` during COM/codec execution and copies outputs back automatically. You can pass user Desktop paths directly to `create_schematic_from_parts`, `create_schematic_from_netlist`, `open_circuit`, `save_circuit`, `get_circuit_image`, `decode_ms14`, `encode_ms14`, `update_component_params`, `export_ms14_spice`, and `simulate_ms14`.
> **TOOL PROFILE**: `mcp_config.json` sets `MULTISIM_MCP_TOOL_PROFILE=daily` (34 focused everyday tools instead of 118). Switch to `full` only if workflow/approval/optimization tools are explicitly needed.

| Component | Path | Notes |
|---|---|---|
| **NI Multisim 14.3 Executable** | `C:\Program Files (x86)\National Instruments\Circuit Design Suite 14.3\Multisim.exe` | Version `14.3.0.0` (32-bit application) |
| **32-bit Python Runtime** | `C:\MultisimMcp\python32\python.exe` | Python 3.12.10 (32-bit) with `multisim-mcp` & `pywin32` |
| **MCP Server Package** | `C:\MultisimMcp\multisim-mcp\mcp_server\multisim_mcp\` | `server.py`, `schematic_builder.py`, `linear_reference.py`, `component_placement.py` |
| **Native `.ms14` Component Pack** | `C:\MultisimMcp\component-pack` | Cached in memory via `_TEMPLATE_CACHE` |
| **Master Database Index (38,845 parts)** | `C:\MultisimMcp\component-db` | Cached in memory via `_MASTER_DB_INDEX` |
| **`ngspice 46` Batch Simulator** | `C:\MultisimMcp\multisim-spice\vendor\Spice64\bin\ngspice_con.exe` | Fast `< 0.3s` SPICE cross-checker (`check.ps1`) |
| **`.ms14` XML Patcher** | `C:\MultisimMcp\multisim-spice\scripts\patch-ms14.ps1` | Restores `.model` cards, PNP/PMOS orientation, and `SimState` |

### Multisim 14 SPICE Netlist Quick Rules
- **Line 1 is always a title comment** (`* Circuit Title`).
- **Ground node MUST be `0`** (never `GND`).
- **Unit suffixes**: `MEG` = $10^6$, `K` = $10^3$, `M` = $10^{-3}$ (never mega!), `U` = $10^{-6}$, `N` = $10^{-9}$, `P` = $10^{-12}$.
- **Sine voltage sources**: Both `DC 0 SIN(0 0.1 1k)` and shorthand `SIN(0 0.1 1k)` are supported by `create_schematic_from_netlist` and automatically configure the native `AC_VOLTAGE` symbol parameters (`0.1Vpk`, `1kHz`, `0V` offset).
