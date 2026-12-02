# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from fpgazero_mcp.paths import data_root
from fpgazero_mcp.tools import proctree
from fpgazero_mcp.tools.errors import LITEX_FAILED, err
from fpgazero_mcp.tools.progress import make_reporter
from fpgazero_mcp.tools.workspace import temporary_workspace

_BOARD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _build_litex_cmd(board: str, args: list[str] | None) -> list[str]:
    if not board:
        raise ValueError("board is required")
    if not _BOARD_RE.fullmatch(board):
        raise ValueError(
            f"Invalid board name '{board}'. "
            "Must be a valid Python module path (letters, digits, underscores, dots)."
        )
    return [sys.executable, "-m", f"litex_boards.targets.{board}"] + (args or [])


def _run_litex(
    board: str,
    args: list[str] | None,
    timeout: int,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    cmd = _build_litex_cmd(board, args)
    report = make_reporter(progress)
    try:
        report(0.1, f"running litex target {board}")
        result = proctree.run_tree(cmd, timeout=timeout)
        report(1.0, "litex run complete")
        details = {
            "cmd": cmd,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
        if result.returncode != 0:
            return err(
                LITEX_FAILED, f"LiteX exited with code {result.returncode}.", **details
            )
        return {"success": True, **details}
    except FileNotFoundError:
        return {
            "success": False,
            "error": "LiteX entrypoint not found.",
            "error_code": "tool_not_found",
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "error": f"LiteX timed out after {timeout} s.",
            "error_code": "timeout",
        }


def litex_build(
    board: str,
    args: list[str] | None = None,
    output_dir: str | None = None,
    timeout: int = 600,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Run LiteX board target with --build. Returns logs and output directory."""
    with temporary_workspace("litex_build_"):
        if output_dir:
            out_dir = Path(output_dir)
        else:
            # Use a persistent directory so build artifacts survive temp cleanup
            out_dir = data_root() / "litex_build" / board
        out_dir.mkdir(parents=True, exist_ok=True)

        build_args = list(args or [])
        if "--build" not in build_args:
            build_args.append("--build")
        if "--output-dir" not in build_args:
            build_args += ["--output-dir", str(out_dir)]

        result = _run_litex(board, build_args, timeout, progress)
        result["output_dir"] = str(out_dir)
        return result


def litex_soc(
    board: str,
    args: list[str] | None = None,
    output_dir: str | None = None,
    timeout: int = 300,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Generate LiteX SoC without building gateware."""
    with temporary_workspace("litex_soc_"):
        if output_dir:
            out_dir = Path(output_dir)
        else:
            # Use a persistent directory so SoC artifacts survive temp cleanup
            out_dir = data_root() / "litex_soc" / board
        out_dir.mkdir(parents=True, exist_ok=True)

        soc_args = list(args or [])
        # Ensure we don't accidentally build
        if "--build" in soc_args:
            soc_args = [a for a in soc_args if a != "--build"]
        if "--no-compile" not in soc_args:
            soc_args.append("--no-compile")
        if "--output-dir" not in soc_args:
            soc_args += ["--output-dir", str(out_dir)]

        result = _run_litex(board, soc_args, timeout, progress)
        result["output_dir"] = str(out_dir)
        return result


def litex_flow(
    board: str,
    args: list[str] | None = None,
    timeout: int = 600,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Generic LiteX flow runner with caller-provided args."""
    return _run_litex(board, args or [], timeout, progress)
