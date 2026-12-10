# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fpgazero_mcp import __version__
from fpgazero_mcp.mcp_lite import CallToolResult, Server, TextContent, Tool
from fpgazero_mcp.toolspecs import all_specs
from fpgazero_mcp.toolspecs._base import build_manager, clamp_timeout, core_registry

logger = logging.getLogger("fpgaZeroMCP")

app = Server("fpgaZeroMCP", version=__version__)


def _tool_progress(fraction: float, message: str) -> None:
    """Bridge tool progress callbacks to MCP notifications/progress.

    No-op unless the client sent a progressToken with the tools/call.
    Safe to invoke from asyncio.to_thread worker threads.
    """
    app.send_progress(fraction, total=1.0, message=message)


# The singletons and the timeout clamp live with the tool specs; these names
# are kept for callers (and tests) that reach them through the server.
_registry = core_registry
_builds = build_manager
_clamp_timeout = clamp_timeout


@functools.cache
def _control_pool() -> ThreadPoolExecutor:
    # Build control (start/status/list/cancel) runs on its own small pool:
    # asyncio's default pool can be filled by long synthesize/place_and_route
    # calls, and cancel_build must not queue behind the work it is cancelling.
    return ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-control")


async def _control(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _control_pool(), functools.partial(func, *args, **kwargs)
    )


# ---------------------------------------------------------------------------
# Tools: each one's schema, argument binding and implementation are declared
# in fpgazero_mcp/toolspecs/. Implementations are imported on first call, so
# a session pays only for the tools it uses.
# ---------------------------------------------------------------------------


@app.list_tools()
async def handle_list_tools() -> list[Tool]:
    return [
        Tool(name=s.name, description=s.description, inputSchema=s.input_schema)
        for s in all_specs().values()
    ]


@app.call_tool()
async def handle_call_tool(name: str, arguments: dict) -> CallToolResult:
    try:
        result: dict | list
        spec = all_specs().get(name)
        if spec is None:
            result = {
                "error": f"Unknown tool: '{name}'",
                "error_code": "invalid_input",
            }
        else:
            func = spec.load()
            kwargs = spec.bind(arguments)
            if spec.progress:
                kwargs["progress"] = _tool_progress
            if spec.runner == "control":
                result = await _control(func, **kwargs)
            elif spec.runner == "inline":
                result = func(**kwargs)
            else:
                result = await asyncio.to_thread(func, **kwargs)

        text = json.dumps(result, indent=2)
        is_err = isinstance(result, dict) and "error" in result
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            isError=is_err,
            # structuredContent must be a JSON object; list results are wrapped
            structuredContent=(
                result if isinstance(result, dict) else {"results": result}
            ),
        )

    except KeyError as exc:
        logger.warning("Tool '%s' missing required argument: %s", name, exc)
        err_obj = {
            "error": f"Missing required argument: {exc}",
            "error_code": "invalid_input",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(err_obj))],
            isError=True,
            structuredContent=err_obj,
        )
    except Exception as exc:
        logger.exception("Unhandled error in tool '%s'", name)
        err_obj = {"error": str(exc), "error_code": "internal_error"}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(err_obj))],
            isError=True,
            structuredContent=err_obj,
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
