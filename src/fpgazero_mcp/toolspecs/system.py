# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: toolchain health and board presets."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, impl

SPECS = [
    ToolSpec(
        name="check_tools",
        description="Check which EDA tools are installed and reachable. "
        "Returns tool name, path, and version for each detected binary.",
        input_schema={"type": "object", "properties": {}},
        load=impl("fpgazero_mcp.tools.healthcheck", "check_tools"),
        bind=lambda a: {},
    ),
    ToolSpec(
        name="list_boards",
        description="List all known FPGA board presets with target, device, package, and clock frequency.",
        input_schema={"type": "object", "properties": {}},
        load=impl("fpgazero_mcp.tools.boards", "list_boards"),
        bind=lambda a: {},
        runner="inline",
    ),
]
