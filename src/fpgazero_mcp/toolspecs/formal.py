# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: formal verification."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, clamp_timeout, impl

SPECS = [
    ToolSpec(
        name="formal_verify",
        description="Formally verify HDL assertions with SymbiYosys (sby). Unlike simulate, "
        "this explores every reachable state rather than one stimulus: mode='bmc' "
        "proves no assertion fails within `depth` cycles, mode='prove' attempts an "
        "unbounded proof by k-induction, and mode='cover' finds a trace reaching each "
        "cover() statement. Returns a PASS/FAIL/UNKNOWN verdict with the failing "
        "assertion and counterexample trace. The design must contain assert/assume "
        "properties (SystemVerilog `assert property` or Verilog `assert()` with -formal).",
        input_schema={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "HDL source with assertions (single-file mode)",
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
                    "default": "top",
                    "description": "Name of the module to verify",
                },
                "language": {
                    "type": "string",
                    "enum": ["verilog", "systemverilog", "vhdl"],
                    "default": "verilog",
                    "description": "HDL language variant",
                },
                "mode": {
                    "type": "string",
                    "enum": ["bmc", "prove", "cover", "live"],
                    "default": "bmc",
                    "description": (
                        "bmc = bounded check to `depth`; prove = unbounded k-induction; "
                        "cover = reach each cover statement; live = liveness"
                    ),
                },
                "depth": {
                    "type": "integer",
                    "default": 20,
                    "description": "Cycles to explore for bounded modes (1-10000)",
                },
                "engine": {
                    "type": "string",
                    "enum": [
                        "smtbmc",
                        "smtbmc-yices",
                        "smtbmc-z3",
                        "smtbmc-boolector",
                        "abc-pdr",
                        "aiger-suprove",
                    ],
                    "default": "smtbmc",
                    "description": (
                        "Solver engine. abc-pdr is often far faster for mode='prove'."
                    ),
                },
                "multiclock": {
                    "type": "boolean",
                    "default": False,
                    "description": "Enable multi-clock support (needed for multiple clock domains)",
                },
                "include_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Include directories for `include resolution",
                },
                "defines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Preprocessor defines, e.g. ["FORMAL", "WIDTH=8"]',
                },
                "timeout": {
                    "type": "integer",
                    "default": 300,
                    "description": "Timeout in seconds",
                },
            },
            "required": [],
        },
        load=impl("fpgazero_mcp.tools.formal", "formal_verify"),
        bind=lambda a: dict(
            code=a.get("code", ""),
            files=a.get("files"),
            project_dir=a.get("project_dir"),
            top_module=a.get("top_module", "top"),
            language=a.get("language", "verilog"),
            mode=a.get("mode", "bmc"),
            depth=a.get("depth", 20),
            engine=a.get("engine", "smtbmc"),
            multiclock=a.get("multiclock", False),
            include_dirs=a.get("include_dirs"),
            defines=a.get("defines"),
            timeout=clamp_timeout(a.get("timeout", 300), 300),
        ),
        progress=True,
    ),
]
