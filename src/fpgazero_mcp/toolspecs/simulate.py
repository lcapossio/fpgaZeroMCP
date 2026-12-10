# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: simulation."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="simulate",
        description="Compile and simulate HDL using Icarus Verilog (iverilog + vvp) or GHDL (VHDL). "
        "Provide the design (code, files, or project_dir) and a separate testbench. "
        "Returns all $display/$monitor output (Verilog) or report output (VHDL), "
        "a pass/fail verdict, and a structured VCD waveform summary. "
        "Set return_vcd=true to include the raw VCD text.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.simulate", "simulate"),
        bind=lambda a: dict(
            code=a.get("code", ""),
            testbench=a["testbench"],
            language=a.get("language", "verilog"),
            timeout=clamp_timeout(a.get("timeout", 60), 60),
            return_vcd=a.get("return_vcd", False),
            files=a.get("files"),
            project_dir=a.get("project_dir"),
        ),
    ),
]
