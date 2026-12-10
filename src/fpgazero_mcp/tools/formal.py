# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Formal property verification via SymbiYosys (sby).

sby was already on the build allowlist and in the healthcheck, but there was no
way to reach it except through raw `start_build`. This exposes it as a first-class
tool: it writes the .sby task file, runs it, and returns a structured verdict
(PASS / FAIL / UNKNOWN / ERROR) plus the failing assertion and counterexample
trace, so a client does not have to parse sby's console output.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Callable
from uuid import uuid4

from fpgazero_mcp.paths import data_root
from fpgazero_mcp.tools.errors import (
    err,
    FORMAL_FAILED,
    INTERNAL_ERROR,
    INVALID_INPUT,
    TIMEOUT,
    TOOL_NOT_FOUND,
)
from fpgazero_mcp.tools import proctree
from fpgazero_mcp.tools.progress import make_reporter
from fpgazero_mcp.tools.sources import (
    glob_syntax_error,
    resolve_source_inputs,
    validate_top_module,
)
from fpgazero_mcp.tools.textutil import truncate_log
from fpgazero_mcp.tools.workspace import temporary_workspace

# sby modes. `bmc` bounded-checks assertions, `prove` attempts unbounded proof by
# k-induction, `cover` looks for a trace reaching each cover() statement, and
# `live` checks liveness properties.
MODES = ("bmc", "prove", "cover", "live")

# Engine strings are passed through to the [engines] section verbatim, so they
# are restricted to a known-good set rather than accepting arbitrary text that
# lands in a generated file.
ENGINES = {
    "smtbmc": "smtbmc",
    "smtbmc-yices": "smtbmc yices",
    "smtbmc-z3": "smtbmc z3",
    "smtbmc-boolector": "smtbmc boolector",
    "abc-pdr": "abc pdr",
    "aiger-suprove": "aiger suprove",
}

# Modes that can only ever give a bounded answer: a passing bmc/cover run says
# "no counterexample within depth", not "the property holds". `live` is an
# unbounded liveness check and `prove` an unbounded safety proof.
_BOUNDED_MODES = ("bmc", "cover")

# sby's live mode is only implemented by the aiger suprove engine.
_LIVE_ENGINES = ("aiger-suprove",)

# Include-only files: never compiled on their own.
_HEADER_EXTS = (".vh", ".svh", ".h", ".inc")

# "SBY 12:00:00 [design] DONE (PASS, rc=0)"
_DONE_RE = re.compile(r"DONE \((PASS|FAIL|UNKNOWN|ERROR)[,)]")
# "SBY 12:00:00 [design] engine_0: ##   Assert failed in top: top.sv:12.3-14.6 ($assert$..)"
_ASSERT_RE = re.compile(r"Assert failed in ([^:]+): (.+?)\s*$", re.MULTILINE)
# "SBY 12:00:00 [design] engine_0: ##   Writing trace to VCD file: engine_0/trace.vcd"
_TRACE_RE = re.compile(r"[Ww]riting trace to \w+ file: (\S+)")
# "SBY 12:00:00 [design] summary: engine_0 (smtbmc yices) returned FAIL"
_ENGINE_RE = re.compile(r"summary: engine_\d+ \(([^)]+)\) returned (\w+)")
# "SBY 12:00:00 [design] summary: counterexample trace: design/engine_0/trace.vcd"
_SUMMARY_TRACE_RE = re.compile(r"summary: (?:counterexample trace|trace): (\S+)")
# "ERROR: syntax error, unexpected ..." from the yosys frontend inside sby
_YOSYS_ERROR_RE = re.compile(r"^ERROR: (.+?)\s*$", re.MULTILINE)
_UNSAFE_SCRIPT_ARG = re.compile(r'[\s;#"]')


def _sby_script(
    src_paths: list[str],
    language: str,
    top_module: str,
    include_dirs: list[str] | None = None,
    defines: list[str] | None = None,
    source_include_dirs: list[list[str]] | None = None,
    staged_names: list[str] | None = None,
) -> str:
    """Build the [script] section body.

    This is deliberately not `yosys_read_cmds`: formal verification needs
    `read -formal`, which keeps assert/assume/cover cells and $anyconst/$anyseq
    rather than discarding them the way the synthesis frontend does.

    source_include_dirs, parallel to src_paths, gives directories searched
    before include_dirs for that one source: its original directory. The
    sources are staged flat, so without it a header next to one source could
    be shadowed by a same-named header in a shared include directory (Yosys
    takes the first -I directory that has the file).
    """
    names = staged_names or [os.path.basename(p) for p in src_paths]
    if language == "vhdl":
        # ghdl-yosys-plugin; entity names are lowercased on import.
        files = " ".join(names)
        return f"ghdl --std=08 {files} -e {top_module.lower()}\nprep -top {top_module.lower()}\n"

    def script_dir(directory: str) -> str:
        if _UNSAFE_SCRIPT_ARG.search(directory):
            raise ValueError(
                f"Unsupported characters in formal include path: {directory!r}"
            )
        return directory.replace(chr(92), "/")

    base_flags = ["-formal"]
    if language == "systemverilog":
        base_flags.append("-sv")
    shared = [script_dir(d) for d in include_dirs or []]
    macros: dict[str, str] = {}
    for define in defines or []:
        if _UNSAFE_SCRIPT_ARG.search(define):
            raise ValueError(f"Unsupported characters in formal definition: {define!r}")
        macros[define.partition("=")[0]] = define
    define_flags = [f"-D{define}" for define in macros.values()]

    lines = []
    for i, name in enumerate(names):
        own = source_include_dirs[i] if source_include_dirs else []
        dirs = dict.fromkeys([*(script_dir(d) for d in own), *shared])
        flags = [*base_flags, *(f"-I{d}" for d in dirs), *define_flags]
        lines.append(f"read {' '.join(flags)} {name}")
    lines.append(f"prep -top {top_module}")
    return "\n".join(lines) + "\n"


# Include directories are absolute -I paths in the script, which Yosys splits
# on whitespace without honouring quotes on an option's value. One whose path
# can't be written there (a space in a user name, say) is linked into the
# workspace under a plain name instead, and passed relative to the directory
# sby runs Yosys in, <workspace>/design/src.
_ALIAS_PREFIX = "_fz_inc"
# Listed headers are staged one per subdirectory under this prefix.
_HEADER_PREFIX = "_fz_hdr"


def _alias_dir(tmpdir: str, target: str, cleanup: ExitStack) -> str | None:
    """Link a workspace entry to target; return its -I path for sby's Yosys.

    Windows uses a directory junction (no privilege needed), elsewhere a
    symlink. The link is removed (never followed) before the workspace is.
    Returns None if no link could be made.
    """
    index = 0
    while os.path.lexists(os.path.join(tmpdir, f"{_ALIAS_PREFIX}{index}")):
        index += 1
    name = f"{_ALIAS_PREFIX}{index}"
    link = os.path.join(tmpdir, name)
    try:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(target, link)
            cleanup.callback(os.rmdir, link)  # removes the junction only
        else:
            os.symlink(target, link, target_is_directory=True)
            cleanup.callback(os.unlink, link)
    except OSError:
        return None
    return f"../../{name}"


def _sby_config(
    script: str,
    src_names: list[str],
    mode: str,
    depth: int,
    engine: str,
    multiclock: bool,
) -> str:
    """Assemble a complete .sby task file."""
    options = [f"mode {mode}"]
    # `depth` bounds bmc/cover and the base case of prove's induction. live
    # mode has no depth, and sby rejects options a task doesn't use.
    if mode != "live":
        options.append(f"depth {depth}")
    if multiclock:
        options.append("multiclock on")

    return (
        "[options]\n"
        + "\n".join(options)
        + "\n\n[engines]\n"
        + engine
        + "\n\n[script]\n"
        + script
        + "\n[files]\n"
        + "\n".join(src_names)
        + "\n"
    )


def _parse_sby_log(stdout: str, returncode: int) -> dict:
    """Extract a structured verdict from sby console output."""
    status_match = _DONE_RE.search(stdout)
    if status_match:
        status = status_match.group(1)
    elif returncode == 0:
        status = "PASS"
    else:
        # sby exits 1 on a task error before it ever prints a DONE line.
        status = "ERROR"

    engines = [
        {"engine": m.group(1), "result": m.group(2)}
        for m in _ENGINE_RE.finditer(stdout)
    ]

    assertions = [
        {"module": m.group(1), "location": m.group(2).strip()}
        for m in _ASSERT_RE.finditer(stdout)
    ]

    trace = None
    summary_trace = _SUMMARY_TRACE_RE.search(stdout)
    if summary_trace:
        trace = summary_trace.group(1)
    else:
        written = _TRACE_RE.search(stdout)
        if written:
            trace = written.group(1)

    result: dict = {
        "status": status,
        "engines": engines,
        "failed_assertions": assertions,
    }
    if trace:
        result["counterexample_trace"] = trace
    if status == "ERROR":
        errors = [m.group(1) for m in _YOSYS_ERROR_RE.finditer(stdout)]
        if errors:
            result["errors"] = errors[:10]
    return result


def _keep_traces(tmpdir: str, parsed: dict) -> None:
    """Copy sby's trace files out of the temporary workspace.

    The workspace is deleted when formal_verify returns, so a trace path
    pointing into it would be dangling by the time the caller reads it.
    Traces go under the data root; parsed["counterexample_trace"] is rewritten
    to the kept copy and parsed["traces"] lists all of them.
    """
    workdir = Path(tmpdir) / "design"  # sby names it after design.sby
    # .aiw is the AIGER witness the aiger engines (live mode) write. sby
    # creates the file before the verdict is known, so on a PASS it holds no
    # counterexample and is not published.
    exts = ["*.vcd", "*.yw"]
    if parsed.get("status") != "PASS":
        exts.append("*.aiw")
    # An empty file is not a trace (sby creates the .aiw even when the
    # engine fails before writing anything).
    found = sorted(
        p
        for ext in exts
        for p in workdir.glob(f"engine_*/**/{ext}")
        if p.is_file() and p.stat().st_size > 0
    )
    if not found:
        return
    keep = data_root() / "formal" / uuid4().hex[:12]
    kept: dict[str, str] = {}
    for src in found:
        rel = src.relative_to(workdir).as_posix()
        dst = keep / rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        except OSError:
            continue
        kept[rel] = str(dst)
    if not kept:
        return
    parsed["traces"] = [v for k, v in kept.items() if k.endswith(".vcd")] or list(
        kept.values()
    )
    trace = parsed.get("counterexample_trace")
    if trace:
        # sby reports it relative to tmpdir ("design/engine_0/trace.vcd") or
        # to its workdir ("engine_0/trace.vcd").
        rel = trace.replace("\\", "/").removeprefix("design/")
        if rel in kept:
            parsed["counterexample_trace"] = kept[rel]


def formal_verify(
    code: str = "",
    files: dict[str, str] | None = None,
    project_dir: str | None = None,
    top_module: str = "top",
    language: str = "verilog",
    mode: str = "bmc",
    depth: int = 20,
    engine: str = "smtbmc",
    multiclock: bool = False,
    include_dirs: list[str] | None = None,
    defines: list[str] | None = None,
    timeout: int = 300,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Run SymbiYosys formal verification on a design containing assertions.

    Design source input (provide exactly one): code, files, or project_dir.

    mode:   "bmc" (bounded model check, default), "prove" (unbounded, k-induction),
            "cover" (find a trace reaching each cover statement), or "live".
    depth:  number of cycles to explore for bounded modes.
    engine: a key of ENGINES, e.g. "smtbmc-yices" or "abc-pdr".

    Returns a dict whose "status" is PASS, FAIL, UNKNOWN or ERROR, with the
    failing assertions and the counterexample trace path when status is FAIL.
    Note that a PASS in a bounded mode only means no counterexample exists
    within `depth` cycles; "proved" is reported only for mode="prove".
    """
    report = make_reporter(progress)

    if mode not in MODES:
        return err(
            INVALID_INPUT,
            f"Invalid mode '{mode}'. Must be one of: {', '.join(MODES)}.",
        )
    if engine not in ENGINES:
        return err(
            INVALID_INPUT,
            f"Invalid engine '{engine}'. Must be one of: {', '.join(sorted(ENGINES))}.",
        )
    if mode == "live" and engine not in _LIVE_ENGINES:
        return err(
            INVALID_INPUT,
            f"mode='live' requires engine {' or '.join(_LIVE_ENGINES)} "
            f"(got '{engine}').",
        )
    if not isinstance(depth, int) or depth < 1 or depth > 10000:
        return err(INVALID_INPUT, "depth must be an integer between 1 and 10000.")

    top_err = validate_top_module(top_module)
    if top_err:
        return err(INVALID_INPUT, top_err)

    report(0.05, "Resolving sources")

    # The ExitStack is inside the workspace, so include-directory links made
    # in it are removed before the workspace is deleted.
    with temporary_workspace("formal_") as tmpdir, ExitStack() as cleanup:
        sources, src_err = resolve_source_inputs(
            code, files, project_dir, language, tmpdir
        )
        if src_err:
            return err(INVALID_INPUT, src_err)
        # Every listed file is compiled, in the listed order (a header may
        # define macros later files use). A listed header is staged in a
        # subdirectory of its own, not flat: in Yosys's working directory it
        # would come ahead of every -I and shadow a source's own same-named
        # header. Its original directory is searched as an include dir, so
        # sources that include it still find it.
        src_paths = list(sources.paths)
        listed_header_dirs = list(
            dict.fromkeys(
                os.path.abspath(os.path.dirname(p))
                for p in src_paths
                if p.lower().endswith(_HEADER_EXTS)
            )
        )

        # sby copies [files] entries into its own workdir, so every source has to
        # be reachable from the task file's directory. project_dir sources
        # live elsewhere, so stage copies: sources flat, headers one per
        # subdirectory.
        staged: list[str] = []
        files_lines: list[str] = []
        seen: set[str] = set()
        header_index = 0
        for path in src_paths:
            name = os.path.basename(path)
            is_header = name.lower().endswith(_HEADER_EXTS)
            if not is_header and name in seen:
                return err(
                    INVALID_INPUT,
                    f"Duplicate source basename '{name}'. sby stages sources by "
                    "basename, so file names must be unique across the design.",
                )
            # sby splits [files] lines on whitespace and treats '#' as a
            # comment and '[' as a section header.
            if any(c.isspace() for c in name) or name.startswith(("#", "[")):
                return err(
                    INVALID_INPUT,
                    f"Source file name '{name}' can't be staged for sby: names "
                    "must not contain whitespace or start with '#' or '['.",
                )
            if is_header:
                rel = f"{_HEADER_PREFIX}{header_index}/{name}"
                header_index += 1
                files_lines.append(f"{rel} {rel}")  # sby: <dest> <source>
            else:
                seen.add(name)
                rel = name
                files_lines.append(name)
            dest = os.path.join(tmpdir, *rel.split("/"))
            if os.path.abspath(dest) != os.path.abspath(path):
                try:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    Path(dest).write_bytes(Path(path).read_bytes())
                except OSError as exc:
                    return err(INTERNAL_ERROR, f"Could not stage '{path}': {exc}")
            staged.append(rel)

        # Flattening puts every source in one directory, where Yosys expands
        # file names as glob patterns: 'core[0].v' would read a staged
        # 'core0.v' instead. Checked on the staged names, which are what
        # Yosys reads.
        flat = [n for n in staged if "/" not in n]
        for name in flat:
            if any(c in name for c in "*?["):
                unsupported = glob_syntax_error(name)
                if unsupported:
                    return err(INVALID_INPUT, unsupported)
                pattern = name.replace("[^", "[!")
                clash = [
                    o for o in flat if o != name and fnmatch.fnmatchcase(o, pattern)
                ]
                if clash:
                    return err(
                        INVALID_INPUT,
                        f"Source file name '{name}' is a wildcard pattern that "
                        f"also matches '{clash[0]}', and Yosys expands file "
                        "names as patterns. Rename one of them.",
                    )

        # sby runs yosys on its own copies of the sources, in its workdir, so
        # `include lookups must use absolute directories: the ones given
        # (relative to project_dir), and for a project the root and each
        # source's directory, where its headers sit. Each source searches its
        # own directory first, as it would unstaged.
        base = project_dir or os.getcwd()
        inc_dirs = [
            os.path.abspath(d if os.path.isabs(d) else os.path.join(base, d))
            for d in include_dirs or []
        ]
        inc_dirs.extend(sources.include_dirs)
        own_dirs: list[list[str]] = [[] for _ in src_paths]
        if project_dir:
            own_dirs = [[os.path.abspath(os.path.dirname(p))] for p in src_paths]
            inc_dirs.append(os.path.abspath(project_dir))
            # A listed header's directory goes last (below), as when headers
            # were not compiled: here it could precede a later source's
            # directory and change which same-named header that source gets.
            inc_dirs.extend(
                d
                for p, (d,) in zip(src_paths, own_dirs)
                if not p.lower().endswith(_HEADER_EXTS)
            )
        inc_dirs.extend(listed_header_dirs)
        inc_dirs = list(dict.fromkeys(inc_dirs))

        # Directories the script line can't hold are passed through a link.
        # One that can't be linked is an error, not a skipped directory:
        # dropping it from the search order could let a lower-priority header
        # of the same name win and change the verdict.
        aliases: dict[str, str | None] = {}

        def script_dirs(dirs: list[str]) -> list[str]:
            out: list[str] = []
            if language == "vhdl":
                return out  # the GHDL command takes no include directories
            for d in dirs:
                if not _UNSAFE_SCRIPT_ARG.search(d):
                    out.append(d)
                    continue
                if d not in aliases:
                    aliases[d] = _alias_dir(tmpdir, d, cleanup)
                alias = aliases[d]
                if alias is None:
                    raise ValueError(
                        f"Include directory '{d}' can't be written in a Yosys "
                        "script and no link to it could be created. Move the "
                        "project to a path without spaces."
                    )
                out.append(alias)
            return out

        try:
            script = _sby_script(
                src_paths,
                language,
                top_module,
                script_dirs(inc_dirs),
                [*sources.defines, *(defines or [])],
                [script_dirs(own) for own in own_dirs],
                staged,
            )
        except ValueError as exc:
            return err(INVALID_INPUT, str(exc))
        config = _sby_config(
            script, files_lines, mode, depth, ENGINES[engine], multiclock
        )
        sby_file = os.path.join(tmpdir, "design.sby")
        Path(sby_file).write_text(config, encoding="utf-8")

        report(0.2, f"Running sby ({mode}, depth {depth})")

        try:
            # run_tree, not subprocess.run: sby starts solvers in their own
            # process groups, which a plain timeout would leave running.
            proc = proctree.run_tree(
                # -f overwrites the workdir from any previous run in this tmpdir.
                ["sby", "-f", "design.sby"],
                timeout=timeout,
                cwd=tmpdir,
            )
        except FileNotFoundError:
            return err(
                TOOL_NOT_FOUND,
                "'sby' (SymbiYosys) not found. Install OSS CAD Suite, which bundles it.",
            )
        except subprocess.TimeoutExpired:
            return err(
                TIMEOUT,
                f"Formal verification timed out after {timeout} s. "
                "Reduce depth, or try engine='abc-pdr' for mode='prove'.",
            )

        report(0.9, "Parsing results")

        combined = proc.stdout + proc.stderr
        log_text, log_trunc = truncate_log(combined)
        parsed = _parse_sby_log(combined, proc.returncode)
        status = parsed["status"]

        _keep_traces(tmpdir, parsed)

        result: dict = {
            "success": status == "PASS",
            "tool": "sby",
            "mode": mode,
            "depth": depth if mode != "live" else None,
            "engine": ENGINES[engine],
            "top_module": top_module,
            "language": language,
            "returncode": proc.returncode,
            "log": log_text,
            "log_truncated": log_trunc,
            **parsed,
        }

        if status == "PASS":
            if mode == "prove":
                result["proved"] = True
                result["summary"] = (
                    f"Proved: no reachable state violates the assertions in '{top_module}'."
                )
            elif mode == "cover":
                result["summary"] = (
                    f"All cover statements were reached within {depth} cycles."
                )
            elif mode == "live":
                result["proved"] = True
                result["summary"] = (
                    f"Proved: the liveness properties in '{top_module}' hold."
                )
            else:
                result["proved"] = False
                result["summary"] = (
                    f"No counterexample within {depth} cycles. This is a bounded "
                    "result — use mode='prove' for an unbounded proof."
                )
        elif status == "FAIL":
            detail = ""
            if parsed["failed_assertions"]:
                first = parsed["failed_assertions"][0]
                detail = f" First failure: {first['module']} at {first['location']}."
            result["error"] = f"Property violated in '{top_module}'.{detail}"
            result["error_code"] = FORMAL_FAILED
        elif status == "UNKNOWN":
            result["error"] = (
                "sby returned UNKNOWN — the engine could neither prove nor "
                "refute the properties. For mode='prove' this usually means "
                "induction failed; strengthen the invariant or try engine='abc-pdr'."
            )
            result["error_code"] = FORMAL_FAILED
        else:
            result["error"] = "sby failed to run the task — see log."
            result["error_code"] = FORMAL_FAILED

        if mode in _BOUNDED_MODES:
            result["bounded"] = True

        return result
