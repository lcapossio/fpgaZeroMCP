# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: synthesis."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="synthesize",
        description="Synthesize HDL (Verilog, SystemVerilog, or VHDL) using Yosys or run LiteX backend. "
        "Provide source as: code (single string), files (dict of filename→source), "
        "or project_dir (path to HDL files on disk). "
        "Returns structured resource statistics (stats field: wires, cells, "
        "cells_by_type, ...) and the list of inferred modules. "
        "Logs are truncated on success; full logs are kept on failure. "
        "Supported targets: generic, ice40, ecp5, gowin, xilinx, intel.",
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
        load=impl("fpgazero_mcp.tools.synthesize", "synthesize"),
        bind=lambda a: dict(
            code=a.get("code", ""),
            top_module=a["top_module"],
            target=a.get("target", "generic"),
            language=a.get("language", "verilog"),
            files=a.get("files"),
            project_dir=a.get("project_dir"),
            backend=a.get("backend", "yosys"),
            litex_board=a.get("litex_board"),
            litex_args=a.get("litex_args"),
            timeout=clamp_timeout(a.get("timeout", 120), 120),
        ),
        progress=True,
    ),
]
