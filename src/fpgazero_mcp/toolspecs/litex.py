# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: liteX builds."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="litex_build",
        description="Run LiteX board target with --build. "
        "Returns logs and output directory.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.litex", "litex_build"),
        bind=lambda a: dict(
            board=a["board"],
            args=a.get("args"),
            output_dir=a.get("output_dir"),
            timeout=clamp_timeout(a.get("timeout", 600), 600),
        ),
        progress=True,
    ),
    ToolSpec(
        name="litex_soc",
        description="Generate LiteX SoC without building gateware. "
        "Returns logs and output directory.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.litex", "litex_soc"),
        bind=lambda a: dict(
            board=a["board"],
            args=a.get("args"),
            output_dir=a.get("output_dir"),
            timeout=clamp_timeout(a.get("timeout", 300), 300),
        ),
        progress=True,
    ),
    ToolSpec(
        name="litex_flow",
        description="Run a generic LiteX board target with caller-provided args.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.litex", "litex_flow"),
        bind=lambda a: dict(
            board=a["board"],
            args=a.get("args"),
            timeout=clamp_timeout(a.get("timeout", 600), 600),
        ),
        progress=True,
    ),
]
