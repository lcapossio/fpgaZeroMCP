# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""MCP tool specs: background builds."""

from __future__ import annotations

from fpgazero_mcp.toolspecs._base import ToolSpec, build_manager, impl

SPECS = [
    ToolSpec(
        name="start_build",
        description="Start a long-running build command in the background. "
        "Returns a build_id to check progress with build_status. "
        "Use for synthesis, place-and-route, LiteX builds, Vivado batch runs "
        "(vivado -mode batch -source build.tcl), or any command that takes minutes.",
        input_schema={
            "type": "object",
            "properties": {
                "cmd": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command and arguments, e.g. ['yosys', '-s', 'synth.ys']",
                },
                "label": {
                    "type": "string",
                    "description": "Human-readable label for this build (optional)",
                },
                "work_dir": {
                    "type": "string",
                    "description": "Working directory for the build (optional, defaults to project root)",
                },
            },
            "required": ["cmd"],
        },
        load=lambda: build_manager().start,
        bind=lambda a: dict(
            cmd=a["cmd"], label=a.get("label", ""), work_dir=a.get("work_dir")
        ),
        runner="control",
    ),
    ToolSpec(
        name="build_status",
        description="Check the progress of a background build. "
        "Returns status (running/success/failed), elapsed time, and recent log output.",
        input_schema={
            "type": "object",
            "properties": {
                "build_id": {
                    "type": "string",
                    "description": "Build ID returned by start_build",
                },
                "tail_lines": {
                    "type": "integer",
                    "default": 30,
                    "description": "Number of log lines to return from the end",
                },
                "parse": {
                    "type": "boolean",
                    "default": True,
                    "description": "Parse log for build phase/utilization/timing (set false for fast polling)",
                },
            },
            "required": ["build_id"],
        },
        load=lambda: build_manager().status,
        bind=lambda a: dict(
            build_id=a["build_id"],
            tail_lines=a.get("tail_lines", 30),
            parse=a.get("parse", True),
        ),
        runner="control",
    ),
    ToolSpec(
        name="list_builds",
        description="List all tracked builds (running and finished) with status summary.",
        input_schema={"type": "object", "properties": {}},
        load=lambda: build_manager().list_builds,
        bind=lambda a: {},
        runner="control",
    ),
    ToolSpec(
        name="cancel_build",
        description="Cancel a running background build.",
        input_schema={
            "type": "object",
            "properties": {
                "build_id": {"type": "string", "description": "Build ID to cancel"},
            },
            "required": ["build_id"],
        },
        load=lambda: build_manager().cancel,
        bind=lambda a: dict(build_id=a["build_id"]),
        runner="control",
    ),
    ToolSpec(
        name="cleanup_build_logs",
        description="Delete old build logs and bitstreams to reclaim disk space. "
        "Removes files older than max_age_days, then trims oldest until under max_total_mb.",
        input_schema={
            "type": "object",
            "properties": {
                "max_age_days": {
                    "type": "integer",
                    "default": 7,
                    "description": "Delete logs older than this many days",
                },
                "max_total_mb": {
                    "type": "integer",
                    "default": 500,
                    "description": "Target max total log size in MB",
                },
            },
        },
        load=impl("fpgazero_mcp.tools.build_manager", "BuildManager", "cleanup_logs"),
        bind=lambda a: dict(
            max_age_days=a.get("max_age_days", 7),
            max_total_mb=a.get("max_total_mb", 500),
        ),
    ),
]
