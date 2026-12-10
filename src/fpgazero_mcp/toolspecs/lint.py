# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: hDL linting."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="lint_hdl",
        description="Lint HDL source code using iverilog/verilator (Verilog/SystemVerilog) or ghdl (VHDL). "
        "Use linter='verilator' to enable -Wall checks including multidriven net detection.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.lint", "lint_hdl"),
        bind=lambda a: dict(
            code=a["code"],
            language=a.get("language", "verilog"),
            top_module=a.get("top_module"),
            linter=a.get("linter", "iverilog"),
        ),
    ),
    ToolSpec(
        name="lint_project",
        description="Lint multiple HDL files together so cross-module references resolve. "
        "Pass a dict of filename-to-source pairs. All files are compiled in one invocation "
        "of iverilog/verilator (Verilog/SystemVerilog) or ghdl (VHDL). "
        "Use linter='verilator' to enable -Wall checks including multidriven net detection.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.lint", "lint_project"),
        bind=lambda a: dict(
            files=a["files"],
            language=a.get("language", "verilog"),
            top_module=a.get("top_module"),
            timeout=clamp_timeout(a.get("timeout", 60), 60),
            linter=a.get("linter", "iverilog"),
        ),
    ),
]
