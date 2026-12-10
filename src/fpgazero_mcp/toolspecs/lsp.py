# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: language-server diagnostics and formatting."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, impl

SPECS = [
    ToolSpec(
        name="get_diagnostics",
        description="Return structured lint diagnostics (line, column, severity, message) for HDL source. "
        "Verilog/SystemVerilog: uses Verilator (primary) with verible-verilog-lint as fallback. "
        "VHDL: uses GHDL. "
        "All tools are part of OSS CAD Suite.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.lsp", "get_diagnostics"),
        bind=lambda a: dict(code=a["code"], language=a.get("language", "verilog")),
    ),
    ToolSpec(
        name="format_hdl",
        description="Format HDL source code and return the result. "
        "Verilog/SystemVerilog: uses verible-verilog-format. "
        "VHDL: uses vsg (pip install vsg). "
        "Returns the formatted code and whether it changed.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.lsp", "format_hdl"),
        bind=lambda a: dict(code=a["code"], language=a.get("language", "verilog")),
    ),
]
