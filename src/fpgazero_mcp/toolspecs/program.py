# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: device programming."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="program_fpga",
        description="Flash a bitstream to an FPGA board using iceprog (ice40) or "
        "openFPGALoader (ecp5/gowin/nexus/xilinx). "
        "Provide a packed programming bitstream as base64 or a file path on disk.",
        input_schema={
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
        load=impl("fpgazero_mcp.tools.program", "program_fpga"),
        bind=lambda a: dict(
            target=a["target"],
            bitstream_b64=a.get("bitstream_b64", ""),
            bitstream_path=a.get("bitstream_path", ""),
            programmer=a.get("programmer", ""),
            board=a.get("board", ""),
            timeout=clamp_timeout(a.get("timeout", 60), 60),
        ),
    ),
]
