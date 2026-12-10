# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""
Background build manager for long-running EDA tool invocations.

Starts builds as subprocesses, streams output to log files, and provides
status/progress queries so the caller can poll periodically.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar
from uuid import uuid4

from fpgazero_mcp.paths import data_root
from fpgazero_mcp.tools.proctree import (
    attach,
    group_popen_kwargs,
    release,
    terminate_tree,
)

if TYPE_CHECKING:
    from fpgazero_mcp.tools.build_parser import BuildLogParser


@dataclass
class BuildRecord:
    build_id: str
    label: str
    cmd: list[str]
    log_path: str
    work_dir: str
    start_time: float
    end_time: float | None = None
    returncode: int | None = None
    _process: subprocess.Popen | None = field(default=None, repr=False)
    _cancel_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    @property
    def elapsed_s(self) -> float:
        end = self.end_time or time.time()
        return round(end - self.start_time, 1)

    @property
    def status(self) -> str:
        if self._process is None:
            return "unknown"
        if self.returncode is not None:
            return "success" if self.returncode == 0 else "failed"
        return "running"

    def tail(self, lines: int = 30) -> str:
        """Return the last N lines of the build log (efficient seek from end)."""
        try:
            size = os.path.getsize(self.log_path)
            # For small files, just read all
            if size < 64 * 1024:
                with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                    return "".join(f.readlines()[-lines:])
            # For large files, seek from end
            chunk_size = min(size, lines * 200)  # ~200 bytes per line estimate
            with open(self.log_path, "rb") as f:
                f.seek(max(0, size - chunk_size))
                data = f.read().decode("utf-8", errors="replace")
            return "".join(data.splitlines(keepends=True)[-lines:])
        except FileNotFoundError:
            return ""

    def log_size_kb(self) -> float:
        try:
            return round(os.path.getsize(self.log_path) / 1024, 1)
        except FileNotFoundError:
            return 0.0

    def full_log(self) -> str:
        """Return the entire build log."""
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    # The log is parsed incrementally: each status poll parses only the bytes
    # written since the previous poll, so a poll costs the same at minute 1 and
    # hour 3 of a Vivado run, and counts/tool detection cover the whole log.
    _parser: BuildLogParser | None = field(default=None, init=False, repr=False)
    _parse_offset: int = field(default=0, init=False, repr=False)
    _parse_skipped: int = field(default=0, init=False, repr=False)
    # Set after the first chunk of a line longer than _PARSE_CHUNK_BYTES was
    # parsed: the rest of that line, up to its newline, is dropped rather
    # than parsed as if it were new lines.
    _parse_drop_to_eol: bool = field(default=False, init=False, repr=False)
    _parse_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    # Read granularity for catching up on new log output.
    _PARSE_CHUNK_BYTES = 4 * 1024 * 1024
    # Most unparsed backlog one poll will work through (~4 s of parsing). If a
    # build is first polled after it has already written more than this, the
    # middle of the log is skipped: the head (tool banner) and the most recent
    # output are what the status needs. Reported as log_bytes_skipped.
    _PARSE_MAX_CATCHUP_BYTES = 8 * 1024 * 1024
    _PARSE_HEAD_BYTES = 64 * 1024

    def build_info(self) -> dict:
        """Parse any new log output and return the structured build info."""
        from fpgazero_mcp.tools.build_parser import BuildLogParser

        with self._parse_lock:
            if self._parser is None:
                self._parser = BuildLogParser()
            try:
                self._advance_parser(self._parser)
            except FileNotFoundError:
                pass
            info = self._parser.result()
        if self._parse_skipped:
            info["log_bytes_skipped"] = self._parse_skipped
        return info

    def _advance_parser(self, parser: BuildLogParser) -> None:
        # The monitor thread sets returncode only after the process has exited
        # and its log is closed, so once it is set the file is complete and a
        # final unterminated line can be parsed too.
        finished = self.returncode is not None
        size = os.path.getsize(self.log_path)
        with open(self.log_path, "rb") as f:
            if size - self._parse_offset > self._PARSE_MAX_CATCHUP_BYTES:
                if self._parse_offset == 0:
                    head = f.read(self._PARSE_HEAD_BYTES)
                    head = head[: head.rfind(b"\n") + 1]
                    parser.feed(head.decode("utf-8", errors="replace"))
                    self._parse_offset = len(head)
                # Never seek back into what was already parsed (a log just
                # over the limit would otherwise re-parse most of the head).
                resume = size - self._PARSE_MAX_CATCHUP_BYTES
                if resume > self._parse_offset:
                    # Land on the start of the next full line; starting one
                    # byte early keeps a line that begins exactly at resume.
                    f.seek(resume - 1)
                    skipped_to = f.readline()
                    self._parse_skipped += f.tell() - self._parse_offset
                    self._parse_offset = f.tell()
                    parser.skip()
                    # readline() stops at EOF without a newline when the
                    # writer is mid-line: the rest of that line arrives later
                    # and must be dropped, not parsed as a line of its own.
                    self._parse_drop_to_eol = not skipped_to.endswith(b"\n")
            f.seek(self._parse_offset)
            while True:
                chunk = f.read(self._PARSE_CHUNK_BYTES)
                if not chunk:
                    break
                if self._parse_drop_to_eol:
                    nl = chunk.find(b"\n")
                    drop = len(chunk) if nl < 0 else nl + 1
                    self._parse_drop_to_eol = nl < 0
                    self._parse_skipped += drop
                    self._parse_offset += drop
                    f.seek(self._parse_offset)
                    continue
                at_eof = len(chunk) < self._PARSE_CHUNK_BYTES
                if not (at_eof and finished):
                    # Parse up to the last complete line; the rest is picked
                    # up once its newline has been written.
                    cut = chunk.rfind(b"\n") + 1
                    if cut:
                        chunk = chunk[:cut]
                    elif at_eof:
                        break
                    else:
                        # A single line longer than a chunk: parse its first
                        # chunk as the line and drop the remainder.
                        self._parse_drop_to_eol = True
                    f.seek(self._parse_offset + len(chunk))
                parser.feed(chunk.decode("utf-8", errors="replace"))
                self._parse_offset += len(chunk)

    def to_dict(self, tail_lines: int = 20, parse: bool = True) -> dict:
        result = {
            "build_id": self.build_id,
            "label": self.label,
            "status": self.status,
            "elapsed_s": self.elapsed_s,
            "returncode": self.returncode,
            "log_path": self.log_path,
            "log_size_kb": self.log_size_kb(),
            "tail": self.tail(tail_lines),
        }
        if parse:
            result["build_info"] = self.build_info()
        return result


# Allowed command prefixes for start_build (security allowlist).
# Only EDA-related tools are permitted to prevent arbitrary command execution.
_ALLOWED_COMMANDS = {
    # Synthesis / PnR
    "yosys",
    "nextpnr-ice40",
    "nextpnr-ecp5",
    "nextpnr-nexus",
    "nextpnr-gowin",
    # Simulation / lint
    "ghdl",
    "iverilog",
    "vvp",
    "verilator",
    "verible-verilog-lint",
    # Formal verification
    "sby",
    # Programming
    "iceprog",
    "openFPGALoader",
    "ecpprog",
    # Vendor flows (batch mode; typically driven by a TCL script)
    "vivado",
}

# Python is handled separately via prefix match to avoid version pinning
_PYTHON_PREFIX = "python"


def _allowed_work_roots() -> list[Path]:
    roots = [Path.cwd().resolve(), Path.home().resolve()]
    env_dirs = os.environ.get("FPGAZERO_ALLOWED_DIRS", "").strip()
    if env_dirs:
        for dirname in env_dirs.split(os.pathsep):
            dirname = dirname.strip()
            if dirname:
                roots.append(Path(dirname).resolve())
    return roots


def _validate_build_cmd(cmd: list[str]) -> str | None:
    """Return an error string if cmd is not in the allowlist, else None."""
    if not cmd:
        return "Empty command."
    binary = os.path.basename(cmd[0])
    stem, ext = os.path.splitext(binary)
    if ext.lower() in _WIN_EXE_SUFFIXES:
        binary = stem
    is_python = binary == _PYTHON_PREFIX or binary.startswith(_PYTHON_PREFIX + "3")
    if binary not in _ALLOWED_COMMANDS and not is_python:
        return (
            f"Command '{cmd[0]}' is not in the allowed list. "
            f"Permitted: {sorted(_ALLOWED_COMMANDS)}"
        )
    # Python: restricted to -m with litex modules only
    if is_python:
        if len(cmd) < 3 or cmd[1] != "-m":
            return "Python commands must use '-m <module>' invocation."
        module = cmd[2]
        if not (module.startswith("litex_boards.") or module.startswith("litex.")):
            return f"Python module '{module}' is not allowed. Only litex_boards.* and litex.* are permitted."
    return None


# Executable suffixes a Windows command may carry; Vivado is vivado.bat there.
_WIN_EXE_SUFFIXES = (".exe", ".bat", ".cmd")
# cmd.exe parses a batch file's command line itself, so these characters in
# an argument could start a second command (Python's list quoting only
# protects whitespace). Refused for .bat/.cmd launchers.
_CMD_METACHARS = frozenset('&|<>^%!"\r\n')


def _resolve_executable(
    cmd: list[str], path: str | None = None
) -> tuple[list[str], str | None]:
    """Resolve cmd[0] on PATH; returns (command to run, error or None).

    Popen doesn't apply PATHEXT on Windows, so a bare "vivado" (vivado.bat)
    would not be found; shutil.which does. Unresolvable commands are passed
    through unchanged so Popen reports them as not found.

    Windows only: POSIX Popen already finds the command, and resolving it
    here would change which binary runs: exec searches relative PATH
    entries from the child's cwd (work_dir), shutil.which from ours.
    """
    if os.name != "nt":
        return cmd, None
    exe = shutil.which(cmd[0], path=path) or cmd[0]
    if exe.lower().endswith((".bat", ".cmd")):
        for arg in cmd[1:]:
            if _CMD_METACHARS.intersection(arg):
                return cmd, (
                    f"Argument {arg!r} contains a character cmd.exe treats "
                    f"specially, which isn't allowed when the command is a "
                    f"batch file ({os.path.basename(exe)}): "
                    + " ".join(sorted(_CMD_METACHARS - {"\r", "\n"}))
                )
    return [exe, *cmd[1:]], None


def _validate_work_dir(work_dir: str | None) -> str | None:
    """Return an error string if work_dir is outside allowed filesystem roots."""
    if not work_dir:
        return None
    try:
        resolved = Path(work_dir).resolve()
        if not resolved.is_dir():
            return f"work_dir does not exist or is not a directory: {work_dir}"
        for root in _allowed_work_roots():
            if resolved.is_relative_to(root):
                return None
        return (
            f"work_dir is outside allowed directories. "
            f"Got: {resolved}. Set FPGAZERO_ALLOWED_DIRS to add more roots."
        )
    except (OSError, ValueError) as exc:
        return f"Invalid work_dir: {exc}"


# Kept under the old name: cancel() and existing callers/tests use it.
_terminate_tree = terminate_tree


# Several MCP servers (one per client) share the data root, and each only
# knows its own running builds. A build therefore holds an exclusive flock on
# its log: the build process inherits the descriptor, so the lock lasts as
# long as the build (and any child still holding the log) runs, whichever
# server started it. On Windows an open file cannot be deleted anyway.
def _hold_log_lock(log_file: Any) -> bool:
    """Lock the log for the build's lifetime. False if it could not be."""
    if sys.platform != "win32":
        import fcntl

        try:
            fcntl.flock(log_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False  # e.g. no flock here, or a transient ENOLCK
    return True


def _nolock_marker(log_path: Path) -> Path:
    """Marks a running build whose log is not locked (see _hold_log_lock).

    Cleanup in any server would otherwise take a later successful lock on
    such a log as proof that no build is writing it.
    """
    return log_path.with_suffix(".nolock")


# Without a working lock, a log is taken as abandoned only once it has been
# quiet this long: a running build keeps writing to its log.
_UNLOCKED_IDLE_S = 24 * 3600


def _unlink_unless_locked(path: Path) -> bool:
    """Delete path unless a running build holds its lock. True if deleted."""
    if sys.platform != "win32":
        import fcntl

        marker = _nolock_marker(path)
        # Opened for writing: NFS emulates flock with POSIX record locks, and
        # an exclusive one needs a descriptor open for writing. A read-only
        # file is opened for reading (enough for local flock).
        f: BinaryIO
        try:
            f = open(path, "r+b")
        except PermissionError:
            f = open(path, "rb")
        with f:
            unguarded = marker.exists()
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            except OSError:
                unguarded = True  # no flock here: no build could lock it either
            if unguarded and (
                time.time() - os.fstat(f.fileno()).st_mtime < _UNLOCKED_IDLE_S
            ):
                return False
            path.unlink()
        marker.unlink(missing_ok=True)
        return True
    path.unlink()
    return True


class BuildManager:
    """Manages background builds with log capture and status queries."""

    # Cleanup can be requested independently of any one manager instance.
    _log_lock = threading.Lock()
    _active_logs: ClassVar[set[Path]] = set()

    def __init__(self) -> None:
        self._builds: dict[str, BuildRecord] = {}
        self._lock = threading.Lock()

    def start(
        self,
        cmd: list[str],
        label: str = "",
        work_dir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> dict:
        """Start a build subprocess in the background. Returns build info."""
        err = _validate_build_cmd(cmd)
        if err:
            return {"success": False, "error": err, "error_code": "not_allowed"}
        err = _validate_work_dir(work_dir)
        if err:
            return {"success": False, "error": err, "error_code": "path_security"}

        build_id = uuid4().hex[:8]
        log_dir = (data_root() / "builds").resolve()
        log_path = log_dir / f"{build_id}.log"

        cwd = work_dir or os.getcwd()

        proc_env = os.environ.copy()
        if env:
            proc_env.update(env)

        run_cmd, err = _resolve_executable(cmd, proc_env.get("PATH"))
        if err:
            return {"success": False, "error": err, "error_code": "not_allowed"}

        # Run the build in its own process group/session so cancel() can
        # terminate the whole tree (e.g. LiteX spawning yosys/nextpnr), not
        # just the immediate child.
        popen_kwargs = group_popen_kwargs()

        with self._log_lock:
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_path.open("w", encoding="utf-8")
            except OSError as exc:
                return {
                    "success": False,
                    "error": f"Could not open build log '{log_path}': {exc}",
                    "error_code": "internal_error",
                }

            try:
                with log_file:
                    if not _hold_log_lock(log_file):
                        try:
                            _nolock_marker(log_path).touch()
                        except OSError:
                            pass
                    proc = subprocess.Popen(
                        run_cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        cwd=cwd,
                        env=proc_env,
                        **popen_kwargs,
                    )
                    attach(proc)  # Windows: Job Object, so cancel reaches the tree
            except FileNotFoundError:
                return {
                    "success": False,
                    "error": f"Command not found: {cmd[0]}",
                    "error_code": "tool_not_found",
                }
            except (OSError, ValueError) as exc:
                return {
                    "success": False,
                    "error": str(exc),
                    "error_code": "internal_error",
                }
            self._active_logs.add(log_path)

        record = BuildRecord(
            build_id=build_id,
            label=label or " ".join(cmd[:3]),
            cmd=cmd,
            log_path=str(log_path),
            work_dir=cwd,
            start_time=time.time(),
            _process=proc,
        )

        # Monitor thread — waits for process exit and records result
        def _monitor() -> None:
            proc.wait()
            with record._cancel_lock, self._log_lock:
                if record.returncode is None:
                    record.end_time = time.time()
                    record.returncode = proc.returncode
                self._active_logs.discard(log_path)
                _nolock_marker(log_path).unlink(missing_ok=True)
                # Windows: free the Job Object. Anything the build left
                # running is no longer ours to kill, so it is not killed.
                release(proc)

        t = threading.Thread(target=_monitor, daemon=True)
        t.start()

        with self._lock:
            self._builds[build_id] = record

        return {
            "success": True,
            "build_id": build_id,
            "label": record.label,
            "log_path": str(log_path),
            "message": f"Build started. Check with build_status(build_id='{build_id}').",
        }

    def status(self, build_id: str, tail_lines: int = 30, parse: bool = True) -> dict:
        """Return current status and recent log output for a build.

        Set parse=False to skip full-log parsing (faster for frequent polling).
        """
        with self._lock:
            record = self._builds.get(build_id)
        if not record:
            return {
                "error": f"Unknown build_id: '{build_id}'",
                "error_code": "build_not_found",
            }
        return record.to_dict(tail_lines, parse=parse)

    def list_builds(self) -> list[dict]:
        """Return summary of all tracked builds (no full log parsing for speed)."""
        with self._lock:
            records = list(self._builds.values())
        return [r.to_dict(tail_lines=5, parse=False) for r in records]

    def cancel(self, build_id: str) -> dict:
        """Kill a running build."""
        with self._lock:
            record = self._builds.get(build_id)
        if not record:
            return {
                "error": f"Unknown build_id: '{build_id}'",
                "error_code": "build_not_found",
            }
        with record._cancel_lock:
            if record.status != "running":
                return {
                    "error": f"Build '{build_id}' is not running (status: {record.status}).",
                    "error_code": "invalid_input",
                }

            proc = record._process
            if proc is None:
                return {
                    "error": f"Build '{build_id}' has no associated process.",
                    "error_code": "internal_error",
                }
            _terminate_tree(proc)
            record.end_time = time.time()
            record.returncode = proc.returncode

        return {
            "success": True,
            "build_id": build_id,
            "message": "Build cancelled.",
            "elapsed_s": record.elapsed_s,
        }

    def clear_finished(self) -> dict:
        """Remove completed builds from the tracker."""
        with self._lock:
            finished = [bid for bid, r in self._builds.items() if r.status != "running"]
            for bid in finished:
                del self._builds[bid]
        return {"cleared": len(finished), "remaining": len(self._builds)}

    @staticmethod
    def cleanup_logs(max_age_days: int = 7, max_total_mb: int = 500) -> dict:
        """Delete old build logs and bitstreams to reclaim disk space.

        For each artifact directory (builds/, bitstreams/ under the data
        root): removes files older than max_age_days, then trims by size
        (oldest first) until total size is under max_total_mb.
        Logs for builds running in this server process are skipped.
        """
        root = data_root().resolve()
        with BuildManager._log_lock:
            log_count, log_bytes = BuildManager._cleanup_dir(
                (root / "builds").resolve(),
                "*.log",
                max_age_days,
                max_total_mb,
                BuildManager._active_logs,
            )
        bit_count, bit_bytes = BuildManager._cleanup_dir(
            root / "bitstreams", "*", max_age_days, max_total_mb
        )

        return {
            "deleted": log_count + bit_count,
            "freed_kb": round((log_bytes + bit_bytes) / 1024, 1),
        }

    @staticmethod
    def _cleanup_dir(
        target_dir: Path,
        pattern: str,
        max_age_days: int,
        max_total_mb: int,
        protected: AbstractSet[Path] = frozenset(),
    ) -> tuple[int, int]:
        """Apply the age/size cleanup policy to one directory. Returns (deleted, freed_bytes)."""
        if not target_dir.exists():
            return 0, 0

        entries = []
        for path in target_dir.glob(pattern):
            try:
                stat = path.stat()
            except OSError:
                continue
            if S_ISREG(stat.st_mode):
                entries.append((path, stat))
        entries.sort(key=lambda entry: entry[1].st_mtime)

        cutoff = time.time() - max_age_days * 86400
        total = sum(stat.st_size for _, stat in entries)
        max_bytes = max_total_mb * 1024 * 1024
        deleted = 0
        freed = 0
        for path, stat in entries:
            if stat.st_mtime >= cutoff and total <= max_bytes:
                break
            if path in protected:
                continue
            try:
                if not _unlink_unless_locked(path):
                    continue  # a build in another server is still writing it
            except OSError:
                continue
            total -= stat.st_size
            freed += stat.st_size
            deleted += 1

        return deleted, freed
