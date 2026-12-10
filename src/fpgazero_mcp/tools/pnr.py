# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
from __future__ import annotations

import base64
import contextlib
import errno
import glob as _glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4

from fpgazero_mcp.tools.boards import get_board_preset
from fpgazero_mcp.tools.progress import make_reporter
from fpgazero_mcp.tools.sources import (
    resolve_source_inputs,
    validate_path_in_roots,
    validate_top_module,
    yosys_read_cmds,
)
from fpgazero_mcp.tools.synthesize import SYNTH_CMDS
from fpgazero_mcp.tools.textutil import truncate_log
from fpgazero_mcp.paths import data_root
from fpgazero_mcp.tools.workspace import temporary_workspace

# nextpnr binary per target
NEXTPNR_BIN = {
    "ice40": "nextpnr-ice40",
    "ecp5": "nextpnr-ecp5",
    "nexus": "nextpnr-nexus",
    "gowin": "nextpnr-gowin",
}

# Constraints file extension per target
CONSTRAINTS_EXT = {
    "ice40": ".pcf",
    "ecp5": ".lpf",
    "nexus": ".pdc",
    "gowin": ".cst",
}

# nextpnr output file extension per target
OUTPUT_EXT = {
    "ice40": ".asc",
    "ecp5": ".config",
    "nexus": ".fasm",
    "gowin": "_pnr.json",
}


_RANDOM_SEED_ARGS = ("-r", "--randomize-seed")
# nextpnr's short options (common/kernel/command.cc): flag-only ones can be
# grouped ("-vr"); one that takes a value consumes the rest of the group
# ("-lrun.log" is -l with value "run.log").
_SHORT_FLAGS = frozenset("hvqfrV")
_SHORT_WITH_VALUE = frozenset("lo")


def _short_group_has_r(arg: str) -> bool:
    if len(arg) < 2 or arg[0] != "-" or arg[1] == "-":
        return False
    for ch in arg[1:]:
        if ch == "r":
            return True
        if ch not in _SHORT_FLAGS:
            return False  # a value-taking option or an unknown one ends it
    return False


def has_nextpnr_seed_arg(args: list[str] | None) -> bool:
    """Whether the extra arguments already choose nextpnr's seed.

    That includes -r/--randomize-seed: nextpnr then draws its own seed, so a
    seed supplied by the wrapper would be reported but never used.
    """
    return any(
        arg == "--seed"
        or arg.startswith("--seed=")
        or arg in _RANDOM_SEED_ARGS
        or _short_group_has_r(arg)  # e.g. "-vr", "-fr", "-rlrun.log"
        for arg in args or ()
    )


# Builds that share a persistent work_dir overwrite the same netlist.json,
# fingerprint stamp and routed output. Without serializing them, one build
# can record its fingerprint next to another design's netlist, or collect
# another build's routed output. The thread lock covers this process; the
# OS file lock covers other server processes and is released by the OS if
# a process dies, so it cannot go stale the way an O_EXCL marker can.
_WORK_DIR_LOCK_NAME = ".fpgazero-pnr.lock"
_work_dir_locks: dict[str, threading.Lock] = {}
_work_dir_locks_guard = threading.Lock()


def _try_lock_file(fd: int) -> bool:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False  # held by another build
    except OSError as exc:
        if exc.errno == errno.ENOLCK:
            return False  # out of lock resources for now: retry
        raise  # e.g. EOPNOTSUPP: this filesystem can't lock at all
    return True


def _unlock_file(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _work_dir_lock(work_dir: str, wait_s: float) -> Iterator[str | None]:
    """Hold exclusive use of work_dir.

    Yields None once held, or the reason it could not be held.
    """
    real = os.path.realpath(work_dir)
    key = os.path.normcase(real)
    with _work_dir_locks_guard:
        thread_lock = _work_dir_locks.setdefault(key, threading.Lock())
    deadline = time.monotonic() + max(wait_s, 0.0)
    busy = (
        f"work_dir is in use by another build; still busy after {max(wait_s, 0):.0f} "
        "s. Use a separate work_dir per concurrent build."
    )
    if not thread_lock.acquire(timeout=max(wait_s, 0.0)):
        yield busy
        return
    try:
        try:
            fd = os.open(
                os.path.join(real, _WORK_DIR_LOCK_NAME), os.O_RDWR | os.O_CREAT
            )
        except OSError as exc:
            # Without the file lock another server could build here at the
            # same time, so do not proceed on the thread lock alone.
            yield f"Could not lock work_dir ({_WORK_DIR_LOCK_NAME}): {exc}"
            return
        try:
            try:
                while not _try_lock_file(fd):
                    if time.monotonic() >= deadline:
                        yield busy
                        return
                    time.sleep(0.05)
            except OSError as exc:
                # The filesystem can't lock. As above, the thread lock alone
                # would let another server build here at the same time.
                yield f"Could not lock work_dir ({_WORK_DIR_LOCK_NAME}): {exc}"
                return
            try:
                yield None
            finally:
                _unlock_file(fd)
        finally:
            os.close(fd)
    finally:
        thread_lock.release()


def _find_constraints(project_dir: str, target: str) -> str | None:
    """Auto-detect a constraint file in project_dir for the given target.

    Returns the file path if found, else None.
    """
    ext = CONSTRAINTS_EXT.get(target)
    if not ext:
        return None
    matches = _glob.glob(
        os.path.join(_glob.escape(project_dir), f"**/*{ext}"), recursive=True
    )
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Prefer files in root over subdirectories, then shortest path
        matches.sort(key=lambda p: (p.count(os.sep), len(p)))
        return matches[0]
    return None


_HEADER_EXTS = (".vh", ".svh", ".h", ".inc")
_INCLUDE_RE = re.compile(rb'`include\b(?:[ \t]+"([^"\r\n]+)")?')
_TEXTIO_RE = re.compile(rb"(?i)\btextio\b")


def _header_files(include_dirs: list[str], src_paths: list[str]) -> list[str]:
    """Header files synthesis may `include: those in the include dirs and in
    each source file's own directory (where Yosys also looks).

    They aren't in src_paths, so without this an edited header would leave
    the netlist fingerprint unchanged and a stale netlist would be reused.
    """
    dirs = dict.fromkeys(
        os.path.abspath(d)
        for d in [*include_dirs, *(os.path.dirname(p) for p in src_paths)]
    )
    headers: list[str] = []
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        headers.extend(
            os.path.join(d, n) for n in names if n.lower().endswith(_HEADER_EXTS)
        )
    return headers


def _inputs_digest(
    script: str, src_paths: list[str], include_dirs: list[str]
) -> tuple[str, str]:
    """Fingerprint the synthesis inputs: the yosys script plus every source.

    Used to decide whether a netlist in a persistent work_dir still matches the
    design. Content-based rather than mtime-based on purpose: resolve_sources
    rewrites code/files sources into the work_dir on every run, so their mtimes
    are always newer than the netlist and an mtime check would never reuse.
    Returns the digest and any reason those inputs are unsafe to cache.
    """
    h = hashlib.sha256()
    h.update(script.encode("utf-8"))
    # Which same-named header wins depends on the search order and on the
    # directory each header sits in, so both go into the digest: moving a
    # header to a directory searched earlier must change the fingerprint.
    for directory in include_dirs:
        h.update(b"\0I" + os.path.normcase(os.path.abspath(directory)).encode())
    fingerprinted = {os.path.abspath(path) for path in src_paths}
    issue = ""
    # Yosys embeds initialized memory during synthesis, and the filename can
    # be computed or come from a +define+ (which lands in the script), so any
    # mention of a memory load anywhere in the inputs disables reuse.
    if "readmem" in script:
        issue = "HDL uses $readmemh or $readmemb; memory data can change"
    for path in sorted(src_paths, key=lambda p: os.path.normcase(os.path.abspath(p))):
        h.update(b"\0F" + os.path.normcase(os.path.abspath(path)).encode())
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            issue = "could not fingerprint all synthesis inputs"
            continue
        h.update(b"\0D%d\0" % len(data))
        h.update(data)
        if b"readmem" in data:
            issue = "HDL uses $readmemh or $readmemb; memory data can change"
        elif _TEXTIO_RE.search(data):
            # VHDL can initialize a ROM from a file through textio at
            # elaboration; that file is not among the hashed inputs either.
            issue = "VHDL reads files through textio; their data can change"
        for include in _INCLUDE_RE.finditer(data):
            if include[1]:
                name = os.fsdecode(include[1])
                search_dirs = [os.path.dirname(path), *include_dirs, os.getcwd()]
                candidates = {
                    os.path.abspath(os.path.join(directory, name))
                    for directory in search_dirs
                }
                existing = {p for p in candidates if os.path.isfile(p)}
                if existing and existing <= fingerprinted:
                    continue
            # A computed filename or a header outside our scan can change
            # independently of the files we hashed.
            issue = "could not fingerprint all Verilog include files"
            break
    return h.hexdigest(), issue


def place_and_route(
    code: str = "",
    top_module: str = "",
    target: str = "",
    device: str = "",
    package: str = "",
    constraints: str = "",
    language: str = "verilog",
    files: dict[str, str] | None = None,
    project_dir: str | None = None,
    board: str | None = None,
    nextpnr_args: list[str] | None = None,
    work_dir: str | None = None,
    timeout: int = 300,
    backend: str = "yosys",
    seed: int | None = None,
    target_mhz: float | None = None,
    allow_timing_fail: bool = False,
    reuse_netlist: bool = False,
    synth_directive: str = "default",
    place_directive: str = "default",
    route_directive: str = "default",
    phys_opt: bool = False,
    litex_board: str | None = None,
    litex_args: list[str] | None = None,
    return_bitstream_b64: bool = False,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Synthesize HDL with Yosys then place-and-route with nextpnr.

    Source input (provide exactly one):
      code:        single HDL source as a string
      files:       dict of filename → source code for multi-file designs
      project_dir: path to a directory containing HDL files on disk

    language: "verilog" (default), "systemverilog", or "vhdl".
    board: optional board preset (e.g. "icebreaker") — sets target/device/package/clock.
    nextpnr_args: extra arguments passed to nextpnr (e.g. ["--seed", "42"]).
    seed: nextpnr placer seed. Different seeds give different timing results
          for the same netlist; sweeping them is what `close_timing` does.
    target_mhz: clock target to judge timing against. Defaults to the board
                preset's clock when a board is given.
    allow_timing_fail: pass --timing-allow-fail to nextpnr, so a design that
                routes but misses timing still returns routed output and an
                achieved fmax instead of failing the run. Off by default so
                a plain call still treats missed timing as a failure.
    reuse_netlist: skip synthesis and reuse the netlist.json already present in
                work_dir. Requires work_dir. Lets a seed sweep synthesize once
                and re-run place-and-route only, since the netlist does not
                depend on the placer seed.
    work_dir: path to a persistent working directory. If provided, files and
              synthesis artifacts are kept across runs for incremental workflows.
              The path is returned in the response for reuse.

    constraints: optional PCF/LPF/PDC/CST text. If omitted and project_dir is
                 used, auto-detects constraint files from the project directory.
    return_bitstream_b64: also include the routed output as base64 in the response.
                 By default only bitstream_path (a file on disk) is returned.
                 Open targets set requires_packing before programming.
    progress: optional callback (fraction 0..1, message) invoked at phase
              boundaries; exceptions from it are swallowed.
    """
    report = make_reporter(progress)
    if backend == "litex":
        if not litex_board:
            return {
                "success": False,
                "error": "litex_board is required for LiteX backend.",
                "error_code": "invalid_input",
            }
        from fpgazero_mcp.tools.litex import litex_build

        result = litex_build(
            board=litex_board,
            args=litex_args or [],
            timeout=max(timeout, 300),
            progress=progress,
        )
        result["backend"] = "litex"
        result["note"] = (
            "LiteX backend ignores code/top_module/target/device and runs board build."
        )
        return result

    # Apply board preset (explicit params override preset values)
    preset = get_board_preset(board) if board else None
    if preset:
        target = target or preset["target"]
        device = device or preset["device"]
        package = package or preset.get("package", "")

    # Xilinx has no nextpnr backend — route to the Vivado batch flow.
    if backend == "vivado" or target == "xilinx":
        from fpgazero_mcp.tools.vivado import vivado_place_and_route

        vivado_lock: contextlib.AbstractContextManager[str | None] = (
            contextlib.nullcontext()
        )
        if work_dir:
            # Same rule as nextpnr: one build per work_dir at a time.
            path_err = validate_path_in_roots(work_dir, "work_dir")
            if path_err:
                return {
                    "success": False,
                    "error": path_err,
                    "error_code": "path_security",
                }
            os.makedirs(work_dir, exist_ok=True)
            vivado_lock = _work_dir_lock(work_dir, timeout)
        vivado_deadline = time.monotonic() + timeout
        with vivado_lock as lock_err:
            if lock_err:
                return {"success": False, "error": lock_err, "error_code": "timeout"}
            # Waiting for the lock spends the same budget: the caller's
            # timeout (and close_timing's per-attempt budget) is total.
            remaining = vivado_deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "success": False,
                    "error": f"The {timeout} s timeout expired before Vivado started.",
                    "error_code": "timeout",
                }
            result = vivado_place_and_route(
                code=code,
                top_module=top_module,
                part=device,
                constraints=constraints,
                language=language,
                files=files,
                project_dir=project_dir,
                work_dir=work_dir,
                timeout=max(1, int(remaining)),
                return_bitstream_b64=return_bitstream_b64,
                synth_directive=synth_directive,
                place_directive=place_directive,
                route_directive=route_directive,
                phys_opt=phys_opt,
                progress=progress,
            )
        if board:
            result["board"] = board
        effective_target = target_mhz or (preset or {}).get("clock_mhz")
        timing = result.get("timing")
        if effective_target and timing is not None:
            from fpgazero_mcp.tools.vivado import evaluate_target

            evaluate_target(timing, effective_target)
        return result

    if not target or target not in NEXTPNR_BIN:
        supported = list(NEXTPNR_BIN.keys()) + ["xilinx (Vivado backend)"]
        return {
            "success": False,
            "error": f"Unsupported PnR target '{target}'. Supported: {supported}",
            "error_code": "invalid_input",
        }

    synth_cmd = SYNTH_CMDS.get(target)
    if not synth_cmd:
        return {
            "success": False,
            "error": f"No Yosys synth command for target '{target}'",
            "error_code": "invalid_input",
        }
    if not top_module:
        return {
            "success": False,
            "error": "top_module is required.",
            "error_code": "invalid_input",
        }
    top_err = validate_top_module(top_module)
    if top_err:
        return {"success": False, "error": top_err, "error_code": "invalid_input"}

    # Determine whether to use a persistent work_dir or a temp workspace
    if backend == "yosys" and target != "xilinx":
        if (
            synth_directive != "default"
            or place_directive != "default"
            or route_directive != "default"
            or phys_opt
        ):
            return {
                "success": False,
                "error": (
                    "synth_directive/place_directive/route_directive/phys_opt are "
                    "Vivado-only. For nextpnr targets use `seed` instead."
                ),
                "error_code": "invalid_input",
            }

    if reuse_netlist and not work_dir:
        return {
            "success": False,
            "error": "reuse_netlist requires work_dir (the netlist is read from it).",
            "error_code": "invalid_input",
        }
    if seed is not None and has_nextpnr_seed_arg(nextpnr_args):
        return {
            "success": False,
            "error": (
                "Specify the seed using either seed or nextpnr_args, not both. "
                "-r/--randomize-seed also chooses the seed, so the reported "
                "seed would not be the one nextpnr used."
            ),
            "error_code": "invalid_input",
        }

    use_persistent = bool(work_dir)
    persistent_dir: str = ""
    if use_persistent:
        assert work_dir is not None
        path_err = validate_path_in_roots(work_dir, "work_dir")
        if path_err:
            return {"success": False, "error": path_err, "error_code": "path_security"}
        os.makedirs(work_dir, exist_ok=True)
        persistent_dir = work_dir

    def _run_in(tmpdir: str, deadline: float) -> dict:
        sources, err = resolve_source_inputs(code, files, project_dir, language, tmpdir)
        if err:
            return {"success": False, "error": err, "error_code": "invalid_input"}
        src_paths = sources.paths
        report(0.05, "sources resolved")

        netlist_json = os.path.join(tmpdir, "netlist.json")
        ys_script = os.path.join(tmpdir, "synth.ys")
        out_file = os.path.join(tmpdir, f"out{OUTPUT_EXT[target]}")
        cst_file = os.path.join(tmpdir, f"constraints{CONSTRAINTS_EXT[target]}")

        # Auto-detect include directories and defines from project_dir
        include_dirs: list[str] = []
        if project_dir:
            resolved_proj = str(Path(project_dir).resolve())
            include_dirs = [resolved_proj, *sources.include_dirs]
            # Also add subdirectories with header files
            for root, _dirs, fnames in os.walk(resolved_proj):
                if any(f.endswith((".vh", ".svh")) for f in fnames):
                    if root not in include_dirs:
                        include_dirs.append(root)

        # yosys_read_cmds handles VHDL elaborate in a single ghdl invocation
        read_cmds = yosys_read_cmds(
            src_paths, language, top_module, include_dirs, sources.defines
        )
        netlist_yosys = netlist_json.replace("\\", "/")

        # ghdl-yosys-plugin lowercases VHDL entity names during import
        yosys_top = top_module.lower() if language == "vhdl" else top_module

        script = f"{read_cmds}{synth_cmd} -top {yosys_top} -json {netlist_yosys}\n"
        with open(ys_script, "w", encoding="utf-8") as f:
            f.write(script)

        # ------------------------------------------------------------------
        # Stage 1: Synthesis
        # ------------------------------------------------------------------
        import time as _time

        # deadline was set before any wait for the work_dir lock.
        synth_stdout = ""
        synth_stderr = ""
        netlist_reused = False

        stamp_path = netlist_json + ".inputs"
        digest, fingerprint_issue = _inputs_digest(
            script, src_paths + _header_files(include_dirs, src_paths), include_dirs
        )
        reuse_skipped_reason = fingerprint_issue if reuse_netlist else ""

        if reuse_netlist and not reuse_skipped_reason:
            if not os.path.exists(netlist_json):
                reuse_skipped_reason = "no netlist.json in work_dir yet"
            else:
                try:
                    with open(stamp_path, "r", encoding="utf-8") as f:
                        recorded = f.read().strip()
                except OSError:
                    recorded = ""
                if not recorded:
                    reuse_skipped_reason = (
                        "netlist has no recorded input fingerprint; it was not "
                        "produced by this tool"
                    )
                elif recorded != digest:
                    reuse_skipped_reason = "sources or synthesis options changed"

        if reuse_netlist and not reuse_skipped_reason:
            # Seed sweeps re-run place-and-route against an unchanged netlist;
            # re-synthesizing it every attempt costs time and yields nothing.
            netlist_reused = True
            report(0.1, "reusing netlist from work_dir, skipping synthesis")
        else:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                return {
                    "success": False,
                    "error": f"The {timeout} s timeout expired before synthesis.",
                    "error_code": "timeout",
                }
            synth_timeout = max(1, int(min(max(timeout // 3, 30), remaining)))
            report(0.1, "running yosys synthesis")
            if use_persistent:
                try:
                    Path(stamp_path).unlink(missing_ok=True)
                except OSError as exc:
                    return {
                        "success": False,
                        "stage": "synthesis",
                        "error": f"Could not invalidate the previous netlist fingerprint: {exc}",
                        "error_code": "synthesis_failed",
                    }
            try:
                synth = subprocess.run(
                    ["yosys", "-s", ys_script],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=synth_timeout,
                )
            except FileNotFoundError:
                return {
                    "success": False,
                    "error": "'yosys' not found. Install OSS CAD Suite.",
                    "error_code": "tool_not_found",
                }
            except subprocess.TimeoutExpired:
                return {
                    "success": False,
                    "error": f"Synthesis timed out after {synth_timeout} s.",
                    "error_code": "timeout",
                }
            synth_stdout = synth.stdout
            synth_stderr = synth.stderr

            if synth.returncode != 0:
                return {
                    "success": False,
                    "stage": "synthesis",
                    "error": "Synthesis failed — see stdout/stderr.",
                    "error_code": "synthesis_failed",
                    "stdout": synth.stdout,
                    "stderr": synth.stderr,
                }

            if not os.path.exists(netlist_json):
                return {
                    "success": False,
                    "stage": "synthesis",
                    "error": "Yosys did not produce a netlist JSON.",
                    "error_code": "synthesis_failed",
                    "stdout": synth.stdout,
                    "stderr": synth.stderr,
                }

            # Record what this netlist was built from, so a later
            # reuse_netlist run can tell whether it is still valid.
            if use_persistent and not fingerprint_issue:
                try:
                    with open(stamp_path, "w", encoding="utf-8") as f:
                        f.write(digest)
                except OSError:
                    pass

        report(0.5, "synthesis complete, starting place and route")

        # Resolve constraints: explicit string > auto-detect from project_dir
        effective_cst: str | None = None
        cst_source = "none"
        if constraints:
            with open(cst_file, "w", encoding="utf-8") as f:
                f.write(constraints)
            effective_cst = cst_file
            cst_source = "provided"
        elif project_dir:
            auto_cst = _find_constraints(project_dir, target)
            if auto_cst:
                effective_cst = auto_cst
                cst_source = f"auto-detected: {os.path.basename(auto_cst)}"

        # ------------------------------------------------------------------
        # Stage 2: Place and route
        # ------------------------------------------------------------------
        cmd = _build_cmd(
            NEXTPNR_BIN[target],
            target,
            device,
            package,
            netlist_json,
            out_file,
            effective_cst,
        )
        extra_args = list(nextpnr_args or [])
        if seed is not None:
            extra_args += ["--seed", str(seed)]
        if allow_timing_fail and "--timing-allow-fail" not in extra_args:
            # Without this nextpnr treats a missed clock constraint as a hard
            # error, which would make the attempts in a sweep incomparable:
            # a near miss would return no fmax at all.
            extra_args.append("--timing-allow-fail")
        if extra_args:
            cmd.extend(extra_args)

        pnr_timeout = deadline - _time.monotonic()
        if pnr_timeout <= 0:
            return {
                "success": False,
                "stage": "place_and_route",
                "error": (
                    f"The {timeout} s build timeout expired before place and route."
                ),
                "error_code": "timeout",
                "synth_log": synth_stdout,
            }
        # A routed file left by an earlier run in a reused work_dir must not
        # pass for this run's output: nextpnr can exit 0 without writing one
        # (e.g. --version or --help in nextpnr_args). Removed only once this
        # run is sure to route, so a run that times out first leaves it.
        try:
            Path(out_file).unlink(missing_ok=True)
        except OSError as exc:
            return {
                "success": False,
                "stage": "place_and_route",
                "error": f"Could not remove the previous routed output: {exc}",
                "error_code": "pnr_failed",
            }

        try:
            pnr = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=pnr_timeout,
            )
        except FileNotFoundError:
            return {
                "success": False,
                "error": f"'{NEXTPNR_BIN[target]}' not found. Install OSS CAD Suite.",
                "error_code": "tool_not_found",
            }
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "error": f"Place and route timed out after {pnr_timeout:.2f} s.",
                "error_code": "timeout",
            }

        report(0.9, "place and route finished, collecting results")
        combined_output = pnr.stdout + "\n" + pnr.stderr
        pnr_ok = pnr.returncode == 0
        missing_output = pnr_ok and not os.path.isfile(out_file)
        if missing_output:
            pnr_ok = False

        # Keep full logs on failure; truncate on success so routine runs
        # don't flood the AI client's context (timing/utilization are
        # returned as structured fields anyway).
        synth_log, synth_trunc = (
            truncate_log(synth_stdout) if pnr_ok else (synth_stdout, False)
        )
        pnr_stdout, pnr_trunc = (
            truncate_log(pnr.stdout) if pnr_ok else (pnr.stdout, False)
        )

        result: dict = {
            "success": pnr_ok,
            "stage": "place_and_route",
            "target": target,
            "device": device,
            "package": package,
            "language": language,
            "top_module": top_module,
            "constraints": cst_source,
            "timing": _parse_timing(combined_output),
            "utilization": _parse_utilization(combined_output, target),
            "synth_log": synth_log,
            "pnr_stdout": pnr_stdout,
            "pnr_stderr": pnr.stderr,
        }
        if netlist_reused:
            result["netlist_reused"] = True
        elif reuse_netlist and reuse_skipped_reason:
            # Say so rather than silently re-synthesizing: a caller that asked
            # for reuse is reasoning about how long the run should take.
            result["netlist_reused"] = False
            result["netlist_reuse_skipped"] = reuse_skipped_reason
        if synth_stderr and not pnr_ok:
            result["synth_stderr"] = synth_stderr
        if seed is not None:
            result["seed"] = seed
        if synth_trunc or pnr_trunc:
            result["logs_truncated"] = True
        if missing_output:
            result["error"] = (
                "nextpnr exited successfully but wrote no routed output — see "
                "pnr_stdout/pnr_stderr."
            )
            result["error_code"] = "pnr_failed"
        elif not pnr_ok:
            result["error"] = "Place and route failed — see pnr_stdout/pnr_stderr."
            result["error_code"] = "pnr_failed"

        # Evaluate timing against the explicit target, else the board clock.
        effective_target = target_mhz
        if effective_target is None and preset and preset.get("clock_mhz"):
            effective_target = preset["clock_mhz"]
        if effective_target:
            fmax = result["timing"].get("max_freq_mhz")
            result["timing"]["target_mhz"] = effective_target
            if fmax is not None:
                result["timing"]["meets_target"] = fmax >= effective_target

        # "routed" is deliberately distinct from "success": with
        # allow_timing_fail a design can produce routed output while
        # still missing its clock target, and a sweep needs to tell those apart.
        result["routed"] = pnr_ok and os.path.exists(out_file)

        if board:
            result["board"] = board
        if use_persistent:
            result["work_dir"] = tmpdir
        if nextpnr_args:
            result["nextpnr_args"] = nextpnr_args

        # Keep the existing bitstream fields for the routed nextpnr output.
        # The caller must pack it before sending it to a hardware programmer.
        if pnr_ok and os.path.exists(out_file):
            if use_persistent:
                bitstream_path = out_file
            else:
                bs_dir = data_root() / "bitstreams"
                bs_dir.mkdir(parents=True, exist_ok=True)
                bs_name = f"{top_module}_{target}_{uuid4().hex[:8]}{OUTPUT_EXT[target]}"
                bitstream_path = str(bs_dir / bs_name)
                shutil.copyfile(out_file, bitstream_path)
            result["bitstream_path"] = bitstream_path
            result["bitstream_ext"] = OUTPUT_EXT[target]
            result["requires_packing"] = True
            if return_bitstream_b64:
                with open(out_file, "rb") as bf:
                    result["bitstream_b64"] = base64.b64encode(bf.read()).decode(
                        "ascii"
                    )

        report(1.0, "place and route complete")
        return result

    # One budget for the whole call: time spent waiting for the work_dir
    # counts against it, so close_timing's per-attempt budget holds.
    deadline = time.monotonic() + timeout
    if use_persistent:
        # Hold the work_dir from synthesis through artifact collection, so
        # the netlist, its fingerprint and the routed output stay one set.
        with _work_dir_lock(persistent_dir, timeout) as lock_err:
            if lock_err:
                return {"success": False, "error": lock_err, "error_code": "timeout"}
            return _run_in(persistent_dir, deadline)
    else:
        with temporary_workspace("pnr_") as tmpdir:
            return _run_in(tmpdir, deadline)


def _build_cmd(
    binary: str,
    target: str,
    device: str,
    package: str,
    netlist: str,
    out_file: str,
    constraints: str | None,
) -> list[str]:
    cmd = [binary]

    if target == "ice40":
        cmd += [f"--{device}"]
        if package:
            cmd += ["--package", package]
        cmd += ["--json", netlist, "--asc", out_file]
        if constraints:
            cmd += ["--pcf", constraints]

    elif target == "ecp5":
        cmd += [f"--{device}"]
        if package:
            cmd += ["--package", package]
        cmd += ["--json", netlist, "--textcfg", out_file]
        if constraints:
            cmd += ["--lpf", constraints]

    elif target == "nexus":
        cmd += ["--device", device, "--json", netlist, "--fasm", out_file]
        if constraints:
            cmd += ["--pdc", constraints]

    elif target == "gowin":
        cmd += ["--device", device, "--json", netlist, "--write", out_file]
        if constraints:
            cmd += ["--cst", constraints]

    return cmd


def _parse_timing(output: str) -> dict:
    timing: dict = {}

    # nextpnr may print a placement estimate and a post-route result for the
    # same clock. Use its last observation. The slowest observed clock limits
    # the single frequency target used by the timing sweep.
    frequencies = {}
    for match in re.finditer(
        r"Max frequency for clock\s+(?:'([^'\n]+)'|([^:\n]+)):\s*([\d.]+)\s*MHz",
        output,
    ):
        clock = match[1] or match[2].strip()
        frequencies[clock] = float(match[3])
    if frequencies:
        timing["max_freq_mhz"] = min(frequencies.values())
        timing["max_freq_mhz_by_clock"] = frequencies

    # "Critical path: 7.03 ns"
    paths = re.findall(r"[Cc]ritical path[^:\n]*:\s*([\d.]+)\s*ns", output)
    if paths:
        timing["critical_path_ns"] = float(paths[-1])

    return timing


def _parse_utilization(output: str, target: str) -> dict:
    util: dict = {}

    patterns = {
        "ice40": [
            (r"ICESTORM_LC[:\s]+([\d]+)/\s*([\d]+)", "luts"),
            (r"SB_IO[:\s]+([\d]+)/\s*([\d]+)", "ios"),
            (r"SB_RAM40_4K[:\s]+([\d]+)/\s*([\d]+)", "brams"),
        ],
        "ecp5": [
            (r"LUT4[:\s]+([\d]+)/\s*([\d]+)", "luts"),
            (r"TRELLIS_IO[:\s]+([\d]+)/\s*([\d]+)", "ios"),
            (r"TRELLIS_RAMW[:\s]+([\d]+)/\s*([\d]+)", "brams"),
        ],
        "nexus": [
            (r"OXIDE_COMB[:\s]+([\d]+)/\s*([\d]+)", "luts"),
            (r"OXIDE_FF[:\s]+([\d]+)/\s*([\d]+)", "ffs"),
        ],
        "gowin": [
            (r"LUT[:\s]+([\d]+)/\s*([\d]+)", "luts"),
            (r"FF[:\s]+([\d]+)/\s*([\d]+)", "ffs"),
        ],
    }

    for pattern, label in patterns.get(target, []):
        m = re.search(pattern, output)
        if m:
            util[f"{label}_used"] = int(m.group(1))
            util[f"{label}_total"] = int(m.group(2))

    return util
