# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: the IP core registry."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, core_registry, impl

SPECS = [
    ToolSpec(
        name="list_ip_cores",
        description="List all available IP cores in the registry. Optionally filter by category.",
        input_schema={
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Filter by category, e.g. 'communication' or 'memory'",
                },
            },
        },
        load=lambda: core_registry().list_cores,
        bind=lambda a: dict(category=a.get("category")),
    ),
    ToolSpec(
        name="get_ip_core",
        description="Fetch the full manifest and HDL source files for a named IP core.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Core name, e.g. 'uart_tx' or 'fifo'",
                },
            },
            "required": ["name"],
        },
        load=lambda: core_registry().get_core,
        bind=lambda a: dict(name=a["name"]),
    ),
    ToolSpec(
        name="search_github_cores",
        description="Search GitHub for open-source FPGA IP cores (MIT, BSD, Apache, GPL, etc). "
        "Returns repo names, star counts, descriptions and topics. "
        "Use import_github_core to download a result into the local registry.",
        input_schema={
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
        load=impl("fpgazero_mcp.registry.github", "search_repos"),
        bind=lambda a: dict(
            query=a["query"],
            language=a.get("language"),
            max_results=a.get("max_results", 10),
        ),
    ),
    ToolSpec(
        name="import_github_core",
        description="Download an open-source GitHub repository and add it to the local IP core registry. "
        "Automatically uses FuseSoC CAPI2 metadata (.core file) if one exists in the repo. "
        "After import, the core is immediately available via get_ip_core and generate_ip.",
        input_schema={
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
        load=lambda: core_registry().import_github_core,
        bind=lambda a: dict(
            owner_repo=a["repo"], subdir=a.get("subdir", ""), ref=a.get("ref", "")
        ),
    ),
    ToolSpec(
        name="import_fusesoc_core",
        description="Import a local FuseSoC CAPI2 .core file into the registry. "
        "HDL files referenced in the .core file must exist in the same directory. "
        "Useful when you already have FuseSoC cores checked out locally.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute or relative path to the .core file",
                },
            },
            "required": ["path"],
        },
        load=lambda: core_registry().import_fusesoc_core,
        bind=lambda a: dict(path=a["path"]),
    ),
    ToolSpec(
        name="generate_ip",
        description="Generate a parameterized instance of an IP core. "
        "Returns the HDL source files and a ready-to-paste Verilog instantiation snippet "
        "with the requested parameter values applied.",
        input_schema={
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
        load=lambda: core_registry().generate_ip,
        bind=lambda a: dict(
            name=a["name"],
            parameters=a.get("parameters", {}),
            instance_name=a.get("instance_name"),
        ),
    ),
    ToolSpec(
        name="reload_registry",
        description="Re-scan all core directories and rebuild the IP core cache. "
        "Call after adding cores to disk or editing config.json.",
        input_schema={"type": "object", "properties": {}},
        load=lambda: core_registry().reload,
        bind=lambda a: {},
    ),
]
