# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""The MCP tools the server offers, one spec module per area.

To add a tool, add a ToolSpec to the SPECS list of the module for its area
(or a new module listed in _MODULES). The server lists and dispatches every
spec; nothing in server.py changes.
"""

from __future__ import annotations

import functools
import importlib

from fpgazero_mcp.toolspecs._base import ToolSpec

# Order here is the order of tools/list.
_MODULES = (
    "lint",
    "synthesize",
    "pnr",
    "timing",
    "simulate",
    "formal",
    "cores",
    "lsp",
    "litex",
    "builds",
    "program",
    "system",
)


@functools.cache
def all_specs() -> dict[str, ToolSpec]:
    """Every tool spec, by name, in tools/list order."""
    specs: dict[str, ToolSpec] = {}
    for mod in _MODULES:
        for spec in importlib.import_module(f"{__name__}.{mod}").SPECS:
            if spec.name in specs:
                raise RuntimeError(f"Duplicate MCP tool name '{spec.name}'")
            specs[spec.name] = spec
    return specs
