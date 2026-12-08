# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fpgazero_mcp import __version__
from fpgazero_mcp.mcp_lite import CallToolResult, Server, TextContent, Tool

logger = logging.getLogger("fpgaZeroMCP")

app = Server("fpgaZeroMCP", version=__version__)


def _tool_progress(fraction: float, message: str) -> None:
    """Bridge tool progress callbacks to MCP notifications/progress.

    No-op unless the client sent a progressToken with the tools/call.
    Safe to invoke from asyncio.to_thread worker threads.
    """
    app.send_progress(fraction, total=1.0, message=message)


# Lazy singletons — CoreRegistry does disk I/O and BuildManager allocates a
# lock on construction. Deferring these means sessions that never touch cores
# or background builds pay zero cost for them.
#
# NOTE: tool modules are also imported lazily inside handle_call_tool. This
# shifts failures from server boot to first tool call — a deliberate tradeoff
# for faster start and lower memory footprint per session.
@functools.cache
def _registry():
    from fpgazero_mcp.registry.resolver import CoreRegistry

    return CoreRegistry()


@functools.cache
def _builds():
    from fpgazero_mcp.tools.build_manager import BuildManager

    return BuildManager()


@functools.cache
def _control_pool() -> ThreadPoolExecutor:
    # Build control (start/status/list/cancel) runs on its own small pool:
    # asyncio's default pool can be filled by long synthesize/place_and_route
    # calls, and cancel_build must not queue behind the work it is cancelling.
    return ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-control")


async def _control(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _control_pool(), functools.partial(func, *args, **kwargs)
    )


_MAX_TIMEOUT = 3600  # 1 hour hard cap


def _clamp_timeout(value: int, default: int) -> int:
    """Clamp timeout to a sane range [1, _MAX_TIMEOUT]."""
    if not isinstance(value, int) or value < 1:
        return default
    return min(value, _MAX_TIMEOUT)


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------


@app.list_tools()
async def handle_list_tools() -> list[Tool]:
    return [
        Tool(
            name="lint_hdl",
            description=(
                "Lint HDL source code using iverilog/verilator (Verilog/SystemVerilog) or ghdl (VHDL). "
                "Use linter='verilator' to enable -Wall checks including multidriven net detection."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "HDL source code to lint",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                    "top_module": {
                        "type": "string",
                        "description": "Top-level module name (optional)",
                    },
                    "linter": {
                        "type": "string",
                        "enum": ["iverilog", "verilator"],
                        "default": "iverilog",
                        "description": "Linter backend for Verilog/SV. 'verilator' enables -Wall (multidriven nets, etc.)",
                    },
                },
                "required": ["code"],
            },
        ),
        Tool(
            name="lint_project",
            description=(
                "Lint multiple HDL files together so cross-module references resolve. "
                "Pass a dict of filename-to-source pairs. All files are compiled in one invocation "
                "of iverilog/verilator (Verilog/SystemVerilog) or ghdl (VHDL). "
                "Use linter='verilator' to enable -Wall checks including multidriven net detection."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "files": {
                        "type": "object",
                        "description": (
                            "Mapping of filename to source code, "
                            'e.g. {"uart_tx.v": "module uart_tx...", "top.v": "module top..."}'
                        ),
                        "additionalProperties": {"type": "string"},
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                    "top_module": {
                        "type": "string",
                        "description": "Top-level module name (optional)",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 60,
                        "description": "Timeout in seconds",
                    },
                    "linter": {
                        "type": "string",
                        "enum": ["iverilog", "verilator"],
                        "default": "iverilog",
                        "description": "Linter backend for Verilog/SV. 'verilator' enables -Wall (multidriven nets, etc.)",
                    },
                },
                "required": ["files"],
            },
        ),
        Tool(
            name="synthesize",
            description=(
                "Synthesize HDL (Verilog, SystemVerilog, or VHDL) using Yosys or run LiteX backend. "
                "Provide source as: code (single string), files (dict of filename→source), "
                "or project_dir (path to HDL files on disk). "
                "Returns structured resource statistics (stats field: wires, cells, "
                "cells_by_type, ...) and the list of inferred modules. "
                "Logs are truncated on success; full logs are kept on failure. "
                "Supported targets: generic, ice40, ecp5, gowin, xilinx, intel."
            ),
            inputSchema={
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
                        "description": "Name of the top-level module",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                    "target": {
                        "type": "string",
                        "enum": [
                            "generic",
                            "ice40",
                            "ecp5",
                            "nexus",
                            "gowin",
                            "xilinx",
                            "intel",
                        ],
                        "default": "generic",
                        "description": "FPGA family / synthesis target",
                    },
                    "backend": {
                        "type": "string",
                        "enum": ["yosys", "litex"],
                        "default": "yosys",
                        "description": "Synthesis backend",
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
                    "timeout": {
                        "type": "integer",
                        "default": 120,
                        "description": "Timeout in seconds",
                    },
                },
                "required": ["top_module"],
            },
        ),
        Tool(
            name="place_and_route",
            description=(
                "Run RTL synthesis, placement, and routing. Open targets (ice40/ecp5/"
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
                "  xilinx: device=xc7a35tcpg236-1        (full part number; constraints = XDC text)"
            ),
            inputSchema={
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
        ),
        Tool(
            name="close_timing",
            description=(
                "Sweep place-and-route configurations until a clock target is met, "
                "then return the best result. On nextpnr targets it varies the placer "
                "seed against a netlist synthesized once; on Xilinx parts it varies "
                "Vivado strategy directives. Use this instead of calling "
                "place_and_route in a loop when a design misses timing. "
                "'closed' says whether the target was met; a design that routes but "
                "misses timing still returns its best output. Pack open-target output before programming."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "HDL source (single-file mode)",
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
                    "top_module": {"type": "string", "description": "Top module name"},
                    "board": {
                        "type": "string",
                        "description": (
                            "Board preset - sets target/device/package and supplies "
                            "the default clock target. See list_boards."
                        ),
                    },
                    "target": {
                        "type": "string",
                        "enum": ["ice40", "ecp5", "nexus", "gowin", "xilinx"],
                        "description": "FPGA family (not needed when board is given)",
                    },
                    "device": {"type": "string", "description": "Device / Xilinx part"},
                    "package": {"type": "string", "description": "Device package"},
                    "constraints": {
                        "type": "string",
                        "description": (
                            "PCF/LPF/PDC/CST/XDC text; auto-detected from "
                            "project_dir if omitted"
                        ),
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                    },
                    "target_mhz": {
                        "type": "number",
                        "description": (
                            "Clock target to close on. Defaults to the board preset "
                            "clock. Without either, the sweep reports the best fmax "
                            "found but cannot say whether timing closed."
                        ),
                    },
                    "max_attempts": {
                        "type": "integer",
                        "description": (
                            "Configurations to try (default 4 for nextpnr, 3 for "
                            "Vivado). max_attempts x timeout must stay within 3600 s."
                        ),
                    },
                    "seeds": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Explicit nextpnr placer seeds (nextpnr targets only)"
                        ),
                    },
                    "strategies": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "default",
                                "performance",
                                "explore",
                                "no_timing_relaxation",
                            ],
                        },
                        "description": (
                            "Explicit Vivado strategy names (Xilinx targets only)"
                        ),
                    },
                    "stop_when_met": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Stop at the first attempt that meets the target. "
                            "False runs every attempt and reports the spread."
                        ),
                    },
                    "nextpnr_args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Extra nextpnr arguments applied to every attempt"
                        ),
                    },
                    "work_dir": {
                        "type": "string",
                        "description": (
                            "Persistent working directory. Reusing one from a "
                            "previous sweep lets nextpnr attempts skip synthesis."
                        ),
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 300,
                        "description": (
                            "Timeout in seconds PER ATTEMPT, not for the whole sweep"
                        ),
                    },
                    "backend": {
                        "type": "string",
                        "enum": ["yosys", "vivado"],
                        "default": "yosys",
                    },
                    "return_bitstream_b64": {
                        "type": "boolean",
                        "default": False,
                        "description": "Also include the winning output as base64",
                    },
                },
                "required": ["top_module"],
            },
        ),
        Tool(
            name="simulate",
            description=(
                "Compile and simulate HDL using Icarus Verilog (iverilog + vvp) or GHDL (VHDL). "
                "Provide the design (code, files, or project_dir) and a separate testbench. "
                "Returns all $display/$monitor output (Verilog) or report output (VHDL), "
                "a pass/fail verdict, and a structured VCD waveform summary. "
                "Set return_vcd=true to include the raw VCD text."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "HDL design source (single-file mode)",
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
                    "testbench": {
                        "type": "string",
                        "description": "HDL testbench source",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 60,
                        "description": "Timeout in seconds",
                    },
                    "return_vcd": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Include raw VCD waveform text in the response "
                            "(large). Default: structured summary only."
                        ),
                    },
                },
                "required": ["testbench"],
            },
        ),
        Tool(
            name="formal_verify",
            description=(
                "Formally verify HDL assertions with SymbiYosys (sby). Unlike simulate, "
                "this explores every reachable state rather than one stimulus: mode='bmc' "
                "proves no assertion fails within `depth` cycles, mode='prove' attempts an "
                "unbounded proof by k-induction, and mode='cover' finds a trace reaching each "
                "cover() statement. Returns a PASS/FAIL/UNKNOWN verdict with the failing "
                "assertion and counterexample trace. The design must contain assert/assume "
                "properties (SystemVerilog `assert property` or Verilog `assert()` with -formal)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "HDL source with assertions (single-file mode)",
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
                        "default": "top",
                        "description": "Name of the module to verify",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["bmc", "prove", "cover", "live"],
                        "default": "bmc",
                        "description": (
                            "bmc = bounded check to `depth`; prove = unbounded k-induction; "
                            "cover = reach each cover statement; live = liveness"
                        ),
                    },
                    "depth": {
                        "type": "integer",
                        "default": 20,
                        "description": "Cycles to explore for bounded modes (1-10000)",
                    },
                    "engine": {
                        "type": "string",
                        "enum": [
                            "smtbmc",
                            "smtbmc-yices",
                            "smtbmc-z3",
                            "smtbmc-boolector",
                            "abc-pdr",
                            "aiger-suprove",
                        ],
                        "default": "smtbmc",
                        "description": (
                            "Solver engine. abc-pdr is often far faster for mode='prove'."
                        ),
                    },
                    "multiclock": {
                        "type": "boolean",
                        "default": False,
                        "description": "Enable multi-clock support (needed for multiple clock domains)",
                    },
                    "include_dirs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Include directories for `include resolution",
                    },
                    "defines": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": 'Preprocessor defines, e.g. ["FORMAL", "WIDTH=8"]',
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 300,
                        "description": "Timeout in seconds",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="list_ip_cores",
            description="List all available IP cores in the registry. Optionally filter by category.",
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Filter by category, e.g. 'communication' or 'memory'",
                    },
                },
            },
        ),
        Tool(
            name="get_ip_core",
            description="Fetch the full manifest and HDL source files for a named IP core.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Core name, e.g. 'uart_tx' or 'fifo'",
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="search_github_cores",
            description=(
                "Search GitHub for open-source FPGA IP cores (MIT, BSD, Apache, GPL, etc). "
                "Returns repo names, star counts, descriptions and topics. "
                "Use import_github_core to download a result into the local registry."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search terms, e.g. 'uart verilog' or 'riscv softcore'",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "description": "Filter by HDL language (optional)",
                    },
                    "max_results": {
                        "type": "integer",
                        "default": 10,
                        "description": "Maximum number of results to return",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="import_github_core",
            description=(
                "Download an open-source GitHub repository and add it to the local IP core registry. "
                "Automatically uses FuseSoC CAPI2 metadata (.core file) if one exists in the repo. "
                "After import, the core is immediately available via get_ip_core and generate_ip."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "GitHub repo in 'owner/repo' format, e.g. 'ultraembedded/core_uart'",
                    },
                    "subdir": {
                        "type": "string",
                        "description": "Subdirectory within the repo to scope HDL search (for monorepos)",
                    },
                    "ref": {
                        "type": "string",
                        "description": "Branch, tag, or commit SHA (default: repo's default branch)",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="import_fusesoc_core",
            description=(
                "Import a local FuseSoC CAPI2 .core file into the registry. "
                "HDL files referenced in the .core file must exist in the same directory. "
                "Useful when you already have FuseSoC cores checked out locally."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute or relative path to the .core file",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="generate_ip",
            description=(
                "Generate a parameterized instance of an IP core. "
                "Returns the HDL source files and a ready-to-paste Verilog instantiation snippet "
                "with the requested parameter values applied."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Core name, e.g. 'uart_tx' or 'fifo'",
                    },
                    "parameters": {
                        "type": "object",
                        "description": 'Parameter overrides, e.g. {"CLKS_PER_BIT": 434}',
                        "additionalProperties": True,
                    },
                    "instance_name": {
                        "type": "string",
                        "description": "Verilog instance name (default: <core_name>_inst)",
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="get_diagnostics",
            description=(
                "Return structured lint diagnostics (line, column, severity, message) for HDL source. "
                "Verilog/SystemVerilog: uses Verilator (primary) with verible-verilog-lint as fallback. "
                "VHDL: uses GHDL. "
                "All tools are part of OSS CAD Suite."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "HDL source code"},
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                },
                "required": ["code"],
            },
        ),
        Tool(
            name="format_hdl",
            description=(
                "Format HDL source code and return the result. "
                "Verilog/SystemVerilog: uses verible-verilog-format. "
                "VHDL: uses vsg (pip install vsg). "
                "Returns the formatted code and whether it changed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "HDL source code to format",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["verilog", "systemverilog", "vhdl"],
                        "default": "verilog",
                        "description": "HDL language variant",
                    },
                },
                "required": ["code"],
            },
        ),
        Tool(
            name="litex_build",
            description=(
                "Run LiteX board target with --build. "
                "Returns logs and output directory."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "board": {"type": "string", "description": "LiteX board target"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Extra LiteX CLI args",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional output directory",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 600,
                        "description": "Timeout in seconds",
                    },
                },
                "required": ["board"],
            },
        ),
        Tool(
            name="litex_soc",
            description=(
                "Generate LiteX SoC without building gateware. "
                "Returns logs and output directory."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "board": {"type": "string", "description": "LiteX board target"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Extra LiteX CLI args",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional output directory",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 300,
                        "description": "Timeout in seconds",
                    },
                },
                "required": ["board"],
            },
        ),
        Tool(
            name="litex_flow",
            description="Run a generic LiteX board target with caller-provided args.",
            inputSchema={
                "type": "object",
                "properties": {
                    "board": {"type": "string", "description": "LiteX board target"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Extra LiteX CLI args",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 600,
                        "description": "Timeout in seconds",
                    },
                },
                "required": ["board"],
            },
        ),
        Tool(
            name="start_build",
            description=(
                "Start a long-running build command in the background. "
                "Returns a build_id to check progress with build_status. "
                "Use for synthesis, place-and-route, LiteX builds, Vivado batch runs "
                "(vivado -mode batch -source build.tcl), or any command that takes minutes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "cmd": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Command and arguments, e.g. ['yosys', '-s', 'synth.ys']",
                    },
                    "label": {
                        "type": "string",
                        "description": "Human-readable label for this build (optional)",
                    },
                    "work_dir": {
                        "type": "string",
                        "description": "Working directory for the build (optional, defaults to project root)",
                    },
                },
                "required": ["cmd"],
            },
        ),
        Tool(
            name="build_status",
            description=(
                "Check the progress of a background build. "
                "Returns status (running/success/failed), elapsed time, and recent log output."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_id": {
                        "type": "string",
                        "description": "Build ID returned by start_build",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "default": 30,
                        "description": "Number of log lines to return from the end",
                    },
                    "parse": {
                        "type": "boolean",
                        "default": True,
                        "description": "Parse log for build phase/utilization/timing (set false for fast polling)",
                    },
                },
                "required": ["build_id"],
            },
        ),
        Tool(
            name="list_builds",
            description="List all tracked builds (running and finished) with status summary.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="cancel_build",
            description="Cancel a running background build.",
            inputSchema={
                "type": "object",
                "properties": {
                    "build_id": {"type": "string", "description": "Build ID to cancel"},
                },
                "required": ["build_id"],
            },
        ),
        Tool(
            name="check_tools",
            description=(
                "Check which EDA tools are installed and reachable. "
                "Returns tool name, path, and version for each detected binary."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="reload_registry",
            description=(
                "Re-scan all core directories and rebuild the IP core cache. "
                "Call after adding cores to disk or editing config.json."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="cleanup_build_logs",
            description=(
                "Delete old build logs and bitstreams to reclaim disk space. "
                "Removes files older than max_age_days, then trims oldest until under max_total_mb."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "max_age_days": {
                        "type": "integer",
                        "default": 7,
                        "description": "Delete logs older than this many days",
                    },
                    "max_total_mb": {
                        "type": "integer",
                        "default": 500,
                        "description": "Target max total log size in MB",
                    },
                },
            },
        ),
        Tool(
            name="program_fpga",
            description=(
                "Flash a bitstream to an FPGA board using iceprog (ice40) or "
                "openFPGALoader (ecp5/gowin/nexus/xilinx). "
                "Provide a packed programming bitstream as base64 or a file path on disk."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["ice40", "ecp5", "nexus", "gowin", "xilinx"],
                        "description": "FPGA family (used to select default programmer)",
                    },
                    "bitstream_b64": {
                        "type": "string",
                        "description": "Base64-encoded, packed programming bitstream",
                    },
                    "bitstream_path": {
                        "type": "string",
                        "description": "Path to bitstream file on disk",
                    },
                    "programmer": {
                        "type": "string",
                        "enum": ["iceprog", "openFPGALoader"],
                        "description": "Programmer tool (auto-detected from target if omitted)",
                    },
                    "board": {
                        "type": "string",
                        "description": "openFPGALoader --board flag (e.g. 'ulx3s', 'tangnano9k')",
                    },
                    "timeout": {
                        "type": "integer",
                        "default": 60,
                        "description": "Timeout in seconds",
                    },
                },
                "required": ["target"],
            },
        ),
        Tool(
            name="list_boards",
            description="List all known FPGA board presets with target, device, package, and clock frequency.",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------


@app.call_tool()
async def handle_call_tool(name: str, arguments: dict) -> CallToolResult:
    try:
        result: dict | list
        match name:
            case "lint_hdl":
                from fpgazero_mcp.tools.lint import lint_hdl

                result = await asyncio.to_thread(
                    lint_hdl,
                    code=arguments["code"],
                    language=arguments.get("language", "verilog"),
                    top_module=arguments.get("top_module"),
                    linter=arguments.get("linter", "iverilog"),
                )
            case "lint_project":
                from fpgazero_mcp.tools.lint import lint_project

                result = await asyncio.to_thread(
                    lint_project,
                    files=arguments["files"],
                    language=arguments.get("language", "verilog"),
                    top_module=arguments.get("top_module"),
                    timeout=_clamp_timeout(arguments.get("timeout", 60), 60),
                    linter=arguments.get("linter", "iverilog"),
                )
            case "synthesize":
                from fpgazero_mcp.tools.synthesize import synthesize

                result = await asyncio.to_thread(
                    synthesize,
                    code=arguments.get("code", ""),
                    top_module=arguments["top_module"],
                    target=arguments.get("target", "generic"),
                    language=arguments.get("language", "verilog"),
                    files=arguments.get("files"),
                    project_dir=arguments.get("project_dir"),
                    backend=arguments.get("backend", "yosys"),
                    litex_board=arguments.get("litex_board"),
                    litex_args=arguments.get("litex_args"),
                    timeout=_clamp_timeout(arguments.get("timeout", 120), 120),
                    progress=_tool_progress,
                )
            case "place_and_route":
                from fpgazero_mcp.tools.pnr import place_and_route

                result = await asyncio.to_thread(
                    place_and_route,
                    code=arguments.get("code", ""),
                    top_module=arguments["top_module"],
                    target=arguments.get("target", ""),
                    device=arguments.get("device", ""),
                    package=arguments.get("package", ""),
                    constraints=arguments.get("constraints", ""),
                    language=arguments.get("language", "verilog"),
                    files=arguments.get("files"),
                    project_dir=arguments.get("project_dir"),
                    board=arguments.get("board"),
                    nextpnr_args=arguments.get("nextpnr_args"),
                    work_dir=arguments.get("work_dir"),
                    timeout=_clamp_timeout(arguments.get("timeout", 300), 300),
                    backend=arguments.get("backend", "yosys"),
                    litex_board=arguments.get("litex_board"),
                    litex_args=arguments.get("litex_args"),
                    return_bitstream_b64=arguments.get("return_bitstream_b64", False),
                    seed=arguments.get("seed"),
                    target_mhz=arguments.get("target_mhz"),
                    allow_timing_fail=arguments.get("allow_timing_fail", False),
                    synth_directive=arguments.get("synth_directive", "default"),
                    place_directive=arguments.get("place_directive", "default"),
                    route_directive=arguments.get("route_directive", "default"),
                    phys_opt=arguments.get("phys_opt", False),
                    progress=_tool_progress,
                )
            case "close_timing":
                from fpgazero_mcp.tools.timing import close_timing

                result = await asyncio.to_thread(
                    close_timing,
                    code=arguments.get("code", ""),
                    top_module=arguments.get("top_module", ""),
                    target=arguments.get("target", ""),
                    device=arguments.get("device", ""),
                    package=arguments.get("package", ""),
                    constraints=arguments.get("constraints", ""),
                    language=arguments.get("language", "verilog"),
                    files=arguments.get("files"),
                    project_dir=arguments.get("project_dir"),
                    board=arguments.get("board"),
                    target_mhz=arguments.get("target_mhz"),
                    max_attempts=arguments.get("max_attempts", 0),
                    seeds=arguments.get("seeds"),
                    strategies=arguments.get("strategies"),
                    stop_when_met=arguments.get("stop_when_met", True),
                    nextpnr_args=arguments.get("nextpnr_args"),
                    work_dir=arguments.get("work_dir"),
                    timeout=_clamp_timeout(arguments.get("timeout", 300), 300),
                    backend=arguments.get("backend", "yosys"),
                    return_bitstream_b64=arguments.get("return_bitstream_b64", False),
                    progress=_tool_progress,
                )
            case "simulate":
                from fpgazero_mcp.tools.simulate import simulate

                result = await asyncio.to_thread(
                    simulate,
                    code=arguments.get("code", ""),
                    testbench=arguments["testbench"],
                    language=arguments.get("language", "verilog"),
                    timeout=_clamp_timeout(arguments.get("timeout", 60), 60),
                    return_vcd=arguments.get("return_vcd", False),
                    files=arguments.get("files"),
                    project_dir=arguments.get("project_dir"),
                )
            case "formal_verify":
                from fpgazero_mcp.tools.formal import formal_verify

                result = await asyncio.to_thread(
                    formal_verify,
                    code=arguments.get("code", ""),
                    files=arguments.get("files"),
                    project_dir=arguments.get("project_dir"),
                    top_module=arguments.get("top_module", "top"),
                    language=arguments.get("language", "verilog"),
                    mode=arguments.get("mode", "bmc"),
                    depth=arguments.get("depth", 20),
                    engine=arguments.get("engine", "smtbmc"),
                    multiclock=arguments.get("multiclock", False),
                    include_dirs=arguments.get("include_dirs"),
                    defines=arguments.get("defines"),
                    timeout=_clamp_timeout(arguments.get("timeout", 300), 300),
                    progress=_tool_progress,
                )
            case "search_github_cores":
                from fpgazero_mcp.registry.github import search_repos

                result = await asyncio.to_thread(  # type: ignore[arg-type]
                    search_repos,
                    query=arguments["query"],
                    language=arguments.get("language"),
                    max_results=arguments.get("max_results", 10),
                )
            case "import_github_core":
                result = await asyncio.to_thread(
                    _registry().import_github_core,
                    owner_repo=arguments["repo"],
                    subdir=arguments.get("subdir", ""),
                    ref=arguments.get("ref", ""),
                )
            case "import_fusesoc_core":
                result = await asyncio.to_thread(
                    _registry().import_fusesoc_core, path=arguments["path"]
                )
            case "list_ip_cores":
                result = await asyncio.to_thread(  # type: ignore[arg-type]
                    _registry().list_cores, category=arguments.get("category")
                )
            case "get_ip_core":
                result = await asyncio.to_thread(
                    _registry().get_core, arguments["name"]
                )
            case "generate_ip":
                result = await asyncio.to_thread(
                    _registry().generate_ip,
                    name=arguments["name"],
                    parameters=arguments.get("parameters", {}),
                    instance_name=arguments.get("instance_name"),
                )
            case "get_diagnostics":
                from fpgazero_mcp.tools.lsp import get_diagnostics

                result = await asyncio.to_thread(
                    get_diagnostics,
                    code=arguments["code"],
                    language=arguments.get("language", "verilog"),
                )
            case "format_hdl":
                from fpgazero_mcp.tools.lsp import format_hdl

                result = await asyncio.to_thread(
                    format_hdl,
                    code=arguments["code"],
                    language=arguments.get("language", "verilog"),
                )
            case "litex_build":
                from fpgazero_mcp.tools.litex import litex_build

                result = await asyncio.to_thread(
                    litex_build,
                    board=arguments["board"],
                    args=arguments.get("args"),
                    output_dir=arguments.get("output_dir"),
                    timeout=_clamp_timeout(arguments.get("timeout", 600), 600),
                    progress=_tool_progress,
                )
            case "litex_soc":
                from fpgazero_mcp.tools.litex import litex_soc

                result = await asyncio.to_thread(
                    litex_soc,
                    board=arguments["board"],
                    args=arguments.get("args"),
                    output_dir=arguments.get("output_dir"),
                    timeout=_clamp_timeout(arguments.get("timeout", 300), 300),
                    progress=_tool_progress,
                )
            case "litex_flow":
                from fpgazero_mcp.tools.litex import litex_flow

                result = await asyncio.to_thread(
                    litex_flow,
                    board=arguments["board"],
                    args=arguments.get("args"),
                    timeout=_clamp_timeout(arguments.get("timeout", 600), 600),
                    progress=_tool_progress,
                )
            case "start_build":
                result = await _control(
                    _builds().start,
                    cmd=arguments["cmd"],
                    label=arguments.get("label", ""),
                    work_dir=arguments.get("work_dir"),
                )
            case "build_status":
                result = await _control(
                    _builds().status,
                    build_id=arguments["build_id"],
                    tail_lines=arguments.get("tail_lines", 30),
                    parse=arguments.get("parse", True),
                )
            case "list_builds":
                result = await _control(_builds().list_builds)
            case "cancel_build":
                result = await _control(
                    _builds().cancel, build_id=arguments["build_id"]
                )
            case "check_tools":
                from fpgazero_mcp.tools.healthcheck import check_tools

                result = await asyncio.to_thread(check_tools)
            case "reload_registry":
                result = await asyncio.to_thread(_registry().reload)
            case "cleanup_build_logs":
                from fpgazero_mcp.tools.build_manager import BuildManager

                result = await asyncio.to_thread(
                    BuildManager.cleanup_logs,
                    max_age_days=arguments.get("max_age_days", 7),
                    max_total_mb=arguments.get("max_total_mb", 500),
                )
            case "program_fpga":
                from fpgazero_mcp.tools.program import program_fpga

                result = await asyncio.to_thread(
                    program_fpga,
                    target=arguments["target"],
                    bitstream_b64=arguments.get("bitstream_b64", ""),
                    bitstream_path=arguments.get("bitstream_path", ""),
                    programmer=arguments.get("programmer", ""),
                    board=arguments.get("board", ""),
                    timeout=_clamp_timeout(arguments.get("timeout", 60), 60),
                )
            case "list_boards":
                from fpgazero_mcp.tools.boards import list_boards

                result = list_boards()
            case _:
                result = {
                    "error": f"Unknown tool: '{name}'",
                    "error_code": "invalid_input",
                }

        text = json.dumps(result, indent=2)
        is_err = isinstance(result, dict) and "error" in result
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            isError=is_err,
            # structuredContent must be a JSON object; list results are wrapped
            structuredContent=(
                result if isinstance(result, dict) else {"results": result}
            ),
        )

    except KeyError as exc:
        logger.warning("Tool '%s' missing required argument: %s", name, exc)
        err_obj = {
            "error": f"Missing required argument: {exc}",
            "error_code": "invalid_input",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(err_obj))],
            isError=True,
            structuredContent=err_obj,
        )
    except Exception as exc:
        logger.exception("Unhandled error in tool '%s'", name)
        err_obj = {"error": str(exc), "error_code": "internal_error"}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(err_obj))],
            isError=True,
            structuredContent=err_obj,
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
