# build_parser -- Build Log Parser

Single-pass parser for EDA tool build logs. Auto-detects the tool and extracts structured build information.

## Index

- [Supported Tools](#supported-tools)
- [Extracted Information](#extracted-information)
  - [Phases](#phases)
  - [Resource Utilization](#resource-utilization)
  - [Timing](#timing)
  - [Congestion](#congestion)
  - [Progress Estimation](#progress-estimation)
  - [Warning / Error Counts](#warning--error-counts)
- [Health Assessment](#health-assessment)
- [Usage](#usage)

## Supported Tools

| Tool | Detection Signature |
|---|---|
| Yosys | `Yosys \d`, `Executing \w+ pass` |
| nextpnr | `nextpnr`, `Info: Pack/Plac/Rout/Device/Using uarch` |
| Vivado | `Vivado `, `synth_design`, `place_design`, `route_design` |
| Quartus | `quartus_`, `Analysis & Synthesis`, `Fitter (` |
| GHDL | `ghdl`, `GHDL \d`, a `file.vhd:line:col:` diagnostic |

The first match sets `tool`. A script that runs one tool after another
(GHDL, then Yosys, then nextpnr) writes a single log; when a later step of
that chain prints its own output (a numbered Yosys step, or nextpnr's
`Info: Packing`/`Info: Device`/... lines), it takes over `tool`, so phases,
utilization and timing follow the step that is running. Merely naming the
tool (a Yosys log writing `nextpnr_in.json`) does not switch it. Every tool
seen is listed in `tools_detected`. Vivado and Quartus logs never switch.
The switch only goes forward: Yosys output after nextpnr (a second
synthesis in the same script) is read with nextpnr's patterns.

## Extracted Information

### Phases

Each tool has its own phase sequence:

| Tool | Phases |
|---|---|
| Yosys | read_design, synthesis, elaboration, optimization, mapping, write_output |
| nextpnr | packing, placing, routing, timing, bitstream |
| Vivado | synth, opt, phys_opt, place, route, timing, drc, write |
| Quartus | analysis, synth, fit, place, route, sta, asm, eda, pgm |
| GHDL | analyze, elaborate, simulate |

Phases include line counts for duration estimation.

Yosys phases only move forward (read_design, then synthesis or elaboration,
then optimization, mapping, write_output). `synth_*` reads its own cell
library mid-run (a nested step such as `3.1. Executing Verilog-2005
frontend: cells_sim.v`), alternates OPT and TECHMAP dozens of times and runs
HIERARCHY again at the end; following each of those made one synthesis bounce
through about 50 phase changes and finish on "elaboration". Nested frontends
are not counted as reading the design, and only a backend at step depth 1 or
2 (`3.51. Executing JSON backend`) counts as writing output, not abc9's
internal XAIGER backend. A new Yosys run in the same log (step `1.` again)
starts the order over, and so does the next top-level command after output
was written (a `write_rtlil` checkpoint before `synth_*`).

nextpnr placement starts at the placer's own messages (`Info: Placed N
cells`, `Creating initial analytic placement`, `HeAP Placer`), not at the
iCE40 packer's `Info: Placing PLLs..`.

Vivado phases follow the running command (`synth_design`, `opt_design`,
`place_design`, ...), matched at the start of a line as the Tcl echo
(`# place_design`), `Command: place_design`, or a bare command. Numbered
sub-phases and mid-line mentions are ignored, because each command prints
names that belong to other phases (`place_design` prints "Phase 2.5.1
UpdateTiming Before Physical Synthesis"; `route_design` prints "Intermediate
Timing Summary"). A full non-project flow therefore reports
`synth, opt, place, route, timing`. Report output that isn't a phase
(`report_utilization`) counts toward the preceding phase.

### Resource Utilization

| Tool | Resources Parsed |
|---|---|
| nextpnr | LUTs, FFs, BRAMs, IOs, DSPs (iCE40, ECP5, Nexus, Gowin cell types) |
| Vivado | Slice LUTs, Slice Registers, Block RAM, DSPs, Bonded IOB, CLB LUTs/Regs (UltraScale), URAM |
| Quartus | Logic Elements, ALMs, ALUTs, Registers, Memory bits, M-K blocks, DSPs, Pins, PLLs, MLABs |

Each resource reports `used`, `total`, and `pct`. `pct` is not capped: a
design that does not fit reports more than 100 (nextpnr prints
`ICESTORM_LC: 2790/ 1280 217%` before failing placement).

nextpnr cell types per family:

| Resource | iCE40 | ECP5 | Nexus | Gowin |
|---|---|---|---|---|
| luts | ICESTORM_LC | TRELLIS_COMB | OXIDE_COMB | LUT4 |
| ffs | (in ICESTORM_LC) | TRELLIS_FF | OXIDE_FF | DFF |
| brams | ICESTORM_RAM | DP16KD | OXIDE_EBR | BSRAM |
| ios | SB_IO | TRELLIS_IO | OXIDE_IO | IOB |
| dsps | ICESTORM_DSP | MULT18X18D | | MULT18X18 |

ECP5's TRELLIS_RAMW is distributed RAM and is not counted as block RAM.

Yosys knows no device capacity, so a synthesis log has no `utilization`.
Instead `cell_counts` holds the cell types from the last `stat` output (the
whole design when there are submodules), for example
`{"SB_LUT4": 35, "SB_DFFER": 19, "SB_CARRY": 12}`. Both the current layout
(`35   SB_LUT4`) and the older `Number of cells:` layout are read; Yosys's
`$scopeinfo` bookkeeping cells are left out.

### Timing

| Metric | Tools |
|---|---|
| Fmax (MHz) | nextpnr, Vivado, Quartus |
| Restricted Fmax | Quartus |
| Critical path (ns) | nextpnr |
| WNS / TNS / WHS / THS / WPWS (ns) | Vivado |
| Setup / Hold / minimum pulse width slack (ns) | Quartus |
| Met (pass/fail) | nextpnr, Quartus |

The nextpnr clock keeps its full quoted name (`clk$SB_IO_IN_$glb_clk`,
`$glbnet$clk$TRELLIS_IO_IN`, `u_tx.clk`). Each clock's last `Max frequency`
line (the routed result) counts. Timing is met only if every clock passes;
`timing.clock` and `timing.fmax_mhz` name a failing clock if there is one, and
a design with several clocks also gets `timing.clocks`
(`{"slow": {"fmax_mhz": 56.37, "met": false}, ...}`).

Vivado slack comes from `report_timing_summary`'s Design Timing Summary table
when the log has one (`slack.wpws_ns` is its pulse width column). The `WNS=`
lines printed by the placer and router are estimates and only count until the
table appears.

Quartus reads both `Worst-case setup slack : X` and Quartus Pro's
`Worst-case setup slack is X` (likewise hold and minimum pulse width, in
`timing.min_pulse_width_slack_ns`). `Critical Warning (332148): Timing
requirements not met` sets `timing.met` to false. These Quartus patterns
only apply to Quartus logs (or ones whose tool isn't known), so a simulation
that prints the same words doesn't fail its health check.

### Congestion

Detected indicators: unrouted nets, routing budget exceeded, congestion level, interconnect usage %.

### Progress Estimation

| Tool | Indicator |
|---|---|
| nextpnr | Placer iteration count, router pass number |
| Vivado | Phase step number (e.g., `3.2`) |
| Quartus | Fitter completion % |

### Warning / Error Counts

Tool-specific patterns avoid false positives:

| Tool | Error Pattern | Warning Pattern |
|---|---|---|
| Yosys | `^ERROR:` or `file:line: ERROR:` | `^Warning:` |
| nextpnr | `^ERROR:` or `Error:` | `^Warning:` or `Warning:` |
| Vivado | `^ERROR:` or `CRITICAL WARNING:` | `^WARNING:` |
| Quartus | `^Error (\d+):` | `^Warning (\d+):` or `^Critical Warning (\d+):` |
| GHDL | `:line:col: error:`, `(assertion error)`/`(assertion failure)` | `:line:col: warning:`, `(assertion warning)` |

Quartus counts critical warnings as warnings, matching its own
`0 errors, 8 warnings` summary. A failed GHDL assertion of severity error or
failure (`tb.vhd:16:5:@100ns:(assertion error): ...`) counts as an error.

## Health Assessment

| Status | Meaning |
|---|---|
| `ok` | No issues detected |
| `warning` | Utilization > 80%, tight timing margin (WNS < 0.5 ns) |
| `critical` | Utilization > 95% (more used than the device has is reported as "over capacity", even when the percentage rounds to 100% or the device has none), timing violated (WNS < 0, any clock's Fmax FAIL, Quartus "Timing requirements not met"), negative hold slack (Quartus hold, Vivado WHS), negative pulse width slack, unrouted nets |
| `error` | Errors found in log |

## Usage

### MCP (via AI assistant)

The parser is used internally by `build_status` -- you don't call it directly via MCP. When you check a build's status, the `build_info` field contains the parsed results.

`build_status` parses the log incrementally: each poll parses only the output written since the previous poll, so polling stays cheap however long the log grows, and warning/error counts cover the whole log. If a build is first polled after it has already written more than 8 MB, the parser reads the head of the log (for tool detection) and the most recent 8 MB, skipping the middle; `build_info.log_bytes_skipped` then reports how much was skipped, and the counts cover only what was parsed. A single line longer than 4 MB is parsed by its first 4 MB only; the rest of it is skipped (and counted in `log_bytes_skipped`) rather than parsed as if it were new lines.

### Python

```python
from fpgazero_mcp.tools.build_parser import parse_build_log

# Parse a log file
with open("build.log") as f:
    result = parse_build_log(f.read())

print(result["tool"])          # "nextpnr"
print(result["phase"])         # "nextpnr_routing"
print(result["phase_label"])   # "Nextpnr: Routing nets"
print(result["health"])        # {"status": "warning", "concerns": [...]}
print(result["utilization"])   # {"luts": {"used": 4200, "total": 5280, "pct": 79.5}}
print(result["timing"])        # {"fmax_mhz": 142.34, "met": true}
print(result["warnings"])      # 5
print(result["errors"])        # 0

# Check phase history with line counts
for phase in result["phase_detail"]:
    print(f"  {phase['phase']}: {phase['lines']} lines")
```

For a log that is still growing, `BuildLogParser` parses it in pieces. Feed it complete lines only; the result is identical to parsing the whole text at once:

```python
from fpgazero_mcp.tools.build_parser import BuildLogParser

parser = BuildLogParser()
parser.feed(first_lines)
print(parser.result()["phase"])
parser.feed(more_lines)        # only the new output is parsed
print(parser.result()["phase"])
```

If part of the log is skipped, call `parser.skip()` before feeding what comes after the gap, so a table the earlier text ended inside isn't continued by unrelated lines.
