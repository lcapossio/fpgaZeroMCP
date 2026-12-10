# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""What a tool spec is, and the helpers specs share.

A spec holds everything the server needs for one MCP tool: its schema, how
its arguments map onto the implementation's parameters, and how to find the
implementation. Specs import nothing heavy: the implementation is loaded on
the first call, so listing tools stays cheap and a broken optional tool fails
on use, not at server start.
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

Arguments = dict[str, Any]


@dataclass(frozen=True)
class ToolSpec:
    """One MCP tool.

    load returns the implementation callable; it runs on every call (cheap
    after the first import), so a test that replaces the function on its
    module is honoured. bind maps the call's arguments to the
    implementation's keyword arguments: a required argument is read with
    a["name"] (a missing one raises KeyError, reported as invalid_input),
    an optional one with a.get("name", default), the same default the schema
    advertises.

    runner: "thread" runs on asyncio's default pool; "control" on the small
    build-control pool, so it never queues behind long tool calls; "inline"
    on the event loop (only for trivial, non-blocking calls). progress: pass
    the server's progress callback as progress=.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    load: Callable[[], Callable[..., Any]]
    bind: Callable[[Arguments], dict[str, Any]]
    runner: Literal["thread", "control", "inline"] = "thread"
    progress: bool = False


def impl(module: str, *attrs: str) -> Callable[[], Callable[..., Any]]:
    """A loader for module.attr[.attr...], resolved when called."""

    def load() -> Callable[..., Any]:
        obj: Any = importlib.import_module(module)
        for attr in attrs:
            obj = getattr(obj, attr)
        return obj

    return load


MAX_TIMEOUT = 3600  # 1 hour hard cap


def clamp_timeout(value: int, default: int) -> int:
    """Clamp timeout to a sane range [1, MAX_TIMEOUT]."""
    if not isinstance(value, int) or value < 1:
        return default
    return min(value, MAX_TIMEOUT)


# Lazy singletons: CoreRegistry does disk I/O and BuildManager allocates a
# lock on construction, so sessions that never touch cores or background
# builds pay nothing for them.
@functools.cache
def core_registry() -> Any:
    from fpgazero_mcp.registry.resolver import CoreRegistry

    return CoreRegistry()


@functools.cache
def build_manager() -> Any:
    from fpgazero_mcp.tools.build_manager import BuildManager

    return BuildManager()
