# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: timing closure."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="close_timing",
        description="Sweep place-and-route configurations until a clock target is met, "
        "then return the best result. On nextpnr targets it varies the placer "
        "seed against a netlist synthesized once; on Xilinx parts it varies "
        "Vivado strategy directives. Use this instead of calling "
        "place_and_route in a loop when a design misses timing. "
        "'closed' says whether the target was met; a design that routes but "
        "misses timing still returns its best output. Pack open-target output before programming.",
        input_schema={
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
                    "description": ("Extra nextpnr arguments applied to every attempt"),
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
        load=impl("fpgazero_mcp.tools.timing", "close_timing"),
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
            target_mhz=a.get("target_mhz"),
            max_attempts=a.get("max_attempts", 0),
            seeds=a.get("seeds"),
            strategies=a.get("strategies"),
            stop_when_met=a.get("stop_when_met", True),
            nextpnr_args=a.get("nextpnr_args"),
            work_dir=a.get("work_dir"),
            timeout=clamp_timeout(a.get("timeout", 300), 300),
            backend=a.get("backend", "yosys"),
            return_bitstream_b64=a.get("return_bitstream_b64", False),
        ),
        progress=True,
    ),
]
