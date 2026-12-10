# pnr -- Place and Route

Full synthesis + place-and-route pipeline: Yosys synthesis to JSON netlist, then nextpnr.

## Index

- [MCP Tool](#mcp-tool)
- [Source Input Modes](#source-input-modes)
- [Board Presets](#board-presets)
- [Supported Targets](#supported-targets)
- [Common Device / Package Values](#common-device--package-values)
- [Parameters](#parameters)
- [Constraint Auto-Detection](#constraint-auto-detection)
- [Bitstream Output](#bitstream-output)
- [Response](#response)
- [Pipeline](#pipeline)
- [Timeout Budget](#timeout-budget)
- [Incremental Workflows (work_dir)](#incremental-workflows-work_dir)
- [Usage](#usage)

## MCP Tool

`place_and_route`

## Source Input Modes

Same as [synthesize](synthesize.md#source-input-modes). Provide exactly one of `code`, `files`, or `project_dir`.

## Board Presets

Pass `board` instead of manually specifying `target`/`device`/`package`. Explicit parameters override the preset.

| Board | Target | Device | Package | Clock (MHz) |
|---|---|---|---|---|
| `icebreaker` | ice40 | up5k | sg48 | 12 |
| `icestick` | ice40 | hx1k | tq144 | 12 |
| `tinyfpga_bx` | ice40 | lp8k | cm81 | 16 |
| `ulx3s_25f` | ecp5 | 25k | CABGA381 | 25 |
| `ulx3s_45f` | ecp5 | 45k | CABGA381 | 25 |
| `ulx3s_85f` | ecp5 | 85k | CABGA381 | 25 |
| `orangecrab_r02` | ecp5 | 25k | CSFBGA285 | 48 |
| `colorlight_i5` | ecp5 | 25k | CABGA256 | 25 |
| `tangnano_9k` | gowin | GW1NR-LV9QN88PC6/I5 | -- | 27 |
| `tangnano_20k` | gowin | GW2A-LV18PG256C8/I7 | -- | 27 |

Use `list_boards` to see all presets. When a board has a `clock_mhz`, the timing result includes `target_mhz` and `meets_target: true/false`.

## Supported Targets

| Target | nextpnr Binary | Constraints | Output |
|---|---|---|---|
| `ice40` | `nextpnr-ice40` | `.pcf` | `.asc` |
| `ecp5` | `nextpnr-ecp5` | `.lpf` | `.config` |
| `nexus` | `nextpnr-nexus` | `.pdc` | `.fasm` |
| `gowin` | `nextpnr-gowin` | `.cst` | `_pnr.json` |

## Common Device / Package Values

| Target | Device | Package |
|---|---|---|
| ice40 | `hx1k`, `hx8k`, `up5k`, `lp1k` | `tq144`, `qn84`, `sg48`, `cm81` |
| ecp5 | `25k`, `45k`, `85k` | `CABGA256`, `CABGA381` |
| nexus | `LIFCL-40-9BG400C` | *(embedded in device string)* |
| gowin | `GW1N-UV4LQ144C6/I5` | *(embedded in device string)* |

## Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `code` | string | `""` | HDL source code (single-file mode) |
| `files` | object | `null` | Multi-file mode: `{"filename": "source", ...}` |
| `project_dir` | string | `null` | Disk mode: path to HDL project directory |
| `top_module` | string | *(required)* | Top-level module name |
| `language` | string | `"verilog"` | `verilog`, `systemverilog`, or `vhdl` |
| `target` | string | `""` | FPGA family (can be omitted if `board` is set) |
| `device` | string | `""` | Device variant (can be omitted if `board` is set) |
| `package` | string | `""` | Package (not needed for nexus/gowin or with `board`) |
| `constraints` | string | `""` | Pin constraints text. If empty, auto-detected from `project_dir`. |
| `board` | string | `null` | Board preset (e.g. `"icebreaker"`) |
| `nextpnr_args` | array | `null` | Extra nextpnr arguments (e.g. `["--seed", "42"]`). `--seed`, `-r` (also inside a short-option group such as `-vr` or `-fr`) and `--randomize-seed` are refused when `seed` is also given (with `-r` nextpnr draws its own seed, so the reported one would be wrong). |
| `work_dir` | string | `null` | Persistent working directory (see below) |
| `timeout` | integer | `300` | Total timeout in seconds (clamped to 1-3600) |
| `backend` | string | `"yosys"` | `yosys` or `litex` |
| `litex_board` | string | `null` | LiteX board (required if backend=litex) |
| `litex_args` | array | `null` | Extra LiteX CLI args |

## Constraint Auto-Detection

When using `project_dir` and `constraints` is empty, the tool automatically searches for a constraint file matching the target:

- ice40: `*.pcf`
- ecp5: `*.lpf`
- nexus: `*.pdc`
- gowin: `*.cst`

If found, it's used automatically. The `constraints` field in the response reports the source (`"auto-detected: pins.pcf"` or `"provided"` or `"none"`).

## Bitstream Output

Successful PnR returns `bitstream_path`, the file's `bitstream_ext`, and
`bitstream_b64` if `return_bitstream_b64` was enabled.

With nextpnr, `requires_packing` is `true`. Pack the routed `.asc`, `.config`,
`.fasm`, or PnR JSON with the target's packer before passing the packed file
to `program_fpga`. For iCE40, run `icepack` on the `.asc` file to produce a
`.bin`. Vivado produces a programming `.bit` file and sets `requires_packing`
to `false`.

## Response

```json
{
  "success": true,
  "stage": "place_and_route",
  "target": "ice40",
  "device": "up5k",
  "package": "sg48",
  "language": "verilog",
  "top_module": "blinky",
  "board": "icebreaker",
  "constraints": "auto-detected: pins.pcf",
  "timing": {
    "max_freq_mhz": 42.5,
    "critical_path_ns": 23.5,
    "target_mhz": 12.0,
    "meets_target": true
  },
  "utilization": { "luts_used": 42, "luts_total": 5280 },
  "bitstream_b64": "...",
  "bitstream_ext": ".asc",
  "requires_packing": true,
  "work_dir": "/path/to/persistent/dir",
  "synth_log": "...",
  "pnr_stdout": "...",
  "pnr_stderr": "..."
}
```

## Pipeline

1. **Source resolution** -- Reads from `code`, `files`, or `project_dir` (with filelist and include path support)
2. **Synthesis** -- Yosys reads HDL (Verilog/SV/VHDL), runs `synth_<target>`, writes JSON netlist
3. **Place and route** -- nextpnr reads the netlist, places and routes with constraints
4. **Output parsing** -- Retains each clock's final reported frequency in `max_freq_mhz_by_clock`. The slowest reported clock sets `max_freq_mhz` for a single frequency target.
5. **Routed output** -- Saves the output file and includes base64 on request. Any routed file left in a reused `work_dir` is deleted before nextpnr runs, so `success`/`routed` only ever describe a file written by this run; if nextpnr exits 0 without writing one (e.g. `--version` in `nextpnr_args`) the result is `pnr_failed`.

## Timeout Budget

The `timeout` parameter is the total budget for both stages. Synthesis gets one third of the budget or 30 seconds, whichever is larger, capped at the total. Place and route uses any time remaining.

## Incremental Workflows (work_dir)

Pass `work_dir` to keep build artifacts across runs:

```python
# First run: full build
r1 = place_and_route(project_dir="~/my_fpga", top_module="top",
                     board="icebreaker", work_dir="~/my_fpga/build")
# work_dir path returned in response

# Second run: files already in work_dir, re-synthesize with different seed
r2 = place_and_route(project_dir="~/my_fpga", top_module="top",
                     board="icebreaker", work_dir="~/my_fpga/build",
                     nextpnr_args=["--seed", "42"])
```

Without `work_dir`, temp files are deleted after each run.

Builds that share a `work_dir` run one at a time, from synthesis through
collecting the routed output, so a netlist, its input fingerprint and the
routed file always belong to the same build. This holds across server
processes too (an OS file lock on `.fpgazero-pnr.lock`, released if a process
dies), and covers Vivado builds as well as nextpnr ones. Time spent waiting
for the directory counts against the build's `timeout`: a build that waits
its whole `timeout` fails with `error_code: "timeout"`, and one that gets the
lock later has only the remaining time to run. If the lock file cannot be
created or locked at all (a filesystem without file locking), the build fails
with a `timeout` error that names the cause rather than run unguarded; a
transient `ENOLCK` is retried like a busy lock. A previous routed file is removed only once this run is about
to route, so a run that times out earlier leaves it in place.
Use a separate `work_dir` per concurrent build.

`reuse_netlist=True` skips synthesis only when the recorded fingerprint still
matches: the Yosys script (including defines and include-dir order), each
source and header by resolved path and contents. Reuse is refused, with the
reason in `netlist_reuse_skipped`, when any input mentions `$readmemh`/
`$readmemb` (including through a `+define+`) or VHDL `textio`, since the
memory files they read are not fingerprinted, or when an `` `include `` cannot
be resolved to a fingerprinted header.

## Usage

### MCP (via AI assistant)

> "PnR this design for the iCEBreaker board."

> "Run place-and-route on my project at ~/projects/blinky targeting ULX3S 85F."

> "Re-run PnR with seed 42 to try for better timing."

### Python

```python
from fpgazero_mcp.tools.pnr import place_and_route

# Board preset (simplest)
result = place_and_route(
    code=open("blinky.v").read(),
    top_module="blinky",
    board="icebreaker",
)
print(result["timing"]["meets_target"])  # True/False vs 12 MHz

# Manual target with constraints
result = place_and_route(
    project_dir="/home/user/my_ecp5_project/",
    top_module="top",
    target="ecp5",
    device="85k",
    package="CABGA381",
    # constraints auto-detected from project dir
)

# With seed and persistent workspace
result = place_and_route(
    code="...", top_module="top",
    board="icebreaker",
    nextpnr_args=["--seed", "5", "--placer", "heap"],
    work_dir="./build/",
)
```
