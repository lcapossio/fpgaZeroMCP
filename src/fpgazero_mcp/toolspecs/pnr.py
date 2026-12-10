# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: place and route."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="place_and_route",
        description="Run RTL synthesis, placement, and routing. Open targets (ice40/ecp5/"
        "nexus/gowin) use Yosys + nextpnr; target=xilinx uses Vivado batch mode "
        "with auto-generated TCL (synth_design, place, route, write_bitstream). "
        "Provide source as: code (single string), files (dict of filename→source), "
        "or project_dir (path to HDL files on disk). "
        "If backend=litex, runs LiteX build and ignores HDL inputs. "
        "Returns max frequency, slack, resource utilization, and "
        "bitstream_path. When requires_packing is true, pack that output before programming. "
        "Set return_bitstream_b64=true to also get the output inline.\n"
        "Common device/package values:\n"
        "  ice40:  device=hx1k|hx8k|up5k|lp1k  package=tq144|qn84|sg48|cm81\n"
        "  ecp5:   device=25k|45k|85k            package=CABGA256|CABGA381\n"
        "  nexus:  device=LIFCL-40-9BG400C       (package embedded in device string)\n"
        "  gowin:  device=GW1N-UV4LQ144C6/I5     (package embedded in device string)\n"
        "  xilinx: device=xc7a35tcpg236-1        (full part number; constraints = XDC text)",
        input_schema={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "HDL source code (single-file mode)",
                },
                "files": {
                    "type": "object",
                    "description": "Multi-file mode: mapping of filename to source code",
                    "additionalProperties": {"type": "string"},
                },
                "project_dir": {
                    "type": "string",
                    "description": "Disk mode: path to directory containing HDL source files",
                },
                "top_module": {
                    "type": "string",
                    "description": "Top-level module name",
                },
                "language": {
                    "type": "string",
                    "enum": ["verilog", "systemverilog", "vhdl"],
                    "default": "verilog",
                    "description": "HDL language variant",
                },
                "target": {
                    "type": "string",
                    "enum": ["ice40", "ecp5", "nexus", "gowin", "xilinx"],
                    "description": "FPGA family (xilinx uses the Vivado backend)",
                },
                "device": {
                    "type": "string",
                    "description": (
                        "Device variant, e.g. 'hx1k', '25k', 'LIFCL-40-9BG400C'; "
                        "for xilinx the full part number, e.g. 'xc7a35tcpg236-1'"
                    ),
                },
                "package": {
                    "type": "string",
                    "description": "Package, e.g. 'tq144', 'CABGA256' (not needed for nexus/gowin)",
                },
                "constraints": {
                    "type": "string",
                    "description": (
                        "Optional pin constraints (PCF/LPF/PDC/CST text; "
                        "XDC text for the Vivado backend)"
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "default": 300,
                    "description": "PnR timeout in seconds",
                },
                "backend": {
                    "type": "string",
                    "enum": ["yosys", "vivado", "litex"],
                    "default": "yosys",
                    "description": (
                        "PnR backend. target=xilinx selects vivado automatically."
                    ),
                },
                "litex_board": {
                    "type": "string",
                    "description": "LiteX board target (required if backend=litex)",
                },
                "litex_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extra LiteX CLI args (backend=litex)",
                },
                "board": {
                    "type": "string",
                    "description": (
                        "Board preset (e.g. 'icebreaker', 'ulx3s_85f'). "
                        "Sets target/device/package/clock automatically."
                    ),
                },
                "nextpnr_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extra nextpnr arguments (e.g. ['--seed', '42', '--placer', 'heap'])",
                },
                "work_dir": {
                    "type": "string",
                    "description": "Persistent working directory for incremental runs. Returned in response for reuse.",
                },
                "seed": {
                    "type": "integer",
                    "description": (
                        "nextpnr placer seed. Different seeds give different "
                        "timing for the same netlist; close_timing sweeps them."
                    ),
                },
                "target_mhz": {
                    "type": "number",
                    "description": (
                        "Clock target to judge timing against. Defaults to the "
                        "board preset clock. Sets timing.meets_target."
                    ),
                },
                "allow_timing_fail": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Let nextpnr return routed output and an achieved fmax "
                        "even when the clock constraint is missed, instead of "
                        "failing the run."
                    ),
                },
                "synth_directive": {
                    "type": "string",
                    "enum": [
                        "default",
                        "PerformanceOptimized",
                        "AreaOptimized_high",
                        "AlternateRoutability",
                        "RuntimeOptimized",
                    ],
                    "default": "default",
                    "description": "Vivado synth_design directive (Xilinx only)",
                },
                "place_directive": {
                    "type": "string",
                    "enum": [
                        "default",
                        "Explore",
                        "ExtraTimingOpt",
                        "ExtraPostPlacementOpt",
                        "WLDrivenBlockPlacement",
                        "RuntimeOptimized",
                    ],
                    "default": "default",
                    "description": "Vivado place_design directive (Xilinx only)",
                },
                "route_directive": {
                    "type": "string",
                    "enum": [
                        "default",
                        "Explore",
                        "AggressiveExplore",
                        "NoTimingRelaxation",
                        "MoreGlobalIterations",
                        "HigherDelayCost",
                        "RuntimeOptimized",
                    ],
                    "default": "default",
                    "description": "Vivado route_design directive (Xilinx only)",
                },
                "phys_opt": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Run Vivado phys_opt_design after placement (Xilinx only)"
                    ),
                },
                "return_bitstream_b64": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Include the output as base64 in the response. "
                        "Default: only bitstream_path (file on disk) is returned."
                    ),
                },
            },
            "required": ["top_module"],
        },
        load=impl("fpgazero_mcp.tools.pnr", "place_and_route"),
        bind=lambda a: dict(
            code=a.get("code", ""),
            top_module=a["top_module"],
            target=a.get("target", ""),
            device=a.get("device", ""),
            package=a.get("package", ""),
            constraints=a.get("constraints", ""),
            language=a.get("language", "verilog"),
            files=a.get("files"),
            project_dir=a.get("project_dir"),
            board=a.get("board"),
            nextpnr_args=a.get("nextpnr_args"),
            work_dir=a.get("work_dir"),
            timeout=clamp_timeout(a.get("timeout", 300), 300),
            backend=a.get("backend", "yosys"),
            litex_board=a.get("litex_board"),
            litex_args=a.get("litex_args"),
            return_bitstream_b64=a.get("return_bitstream_b64", False),
            seed=a.get("seed"),
            target_mhz=a.get("target_mhz"),
            allow_timing_fail=a.get("allow_timing_fail", False),
            synth_directive=a.get("synth_directive", "default"),
            place_directive=a.get("place_directive", "default"),
            route_directive=a.get("route_directive", "default"),
            phys_opt=a.get("phys_opt", False),
        ),
        progress=True,
    ),
]
