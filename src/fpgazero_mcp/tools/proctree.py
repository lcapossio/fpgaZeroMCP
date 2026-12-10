# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Run a tool so that a timeout or cancel stops everything it started.

subprocess.run(timeout=...) kills only the immediate child. Tools that spawn
their own workers outlive it: sby starts solver processes in separate process
groups, and on Windows `vivado` is vivado.bat, so the child is cmd.exe and
Vivado itself is a grandchild. Those survivors keep computing, and because they
hold the captured stdout/stderr pipes open, run() itself blocks until they
finish -- a 300 s timeout can turn into an hour.

Windows: the child is assigned to a Job Object right after Popen. Every process
it starts inherits the job, so TerminateJobObject reaches the whole tree even
after the launcher (cmd.exe running a .bat) has exited -- something
`taskkill /T`, which walks the tree from a live PID, cannot do. If the job
cannot be created or assigned, taskkill is the fallback.

POSIX: the child leads its own session. Before signalling, the process table
(`ps`) is snapshotted and every descendant collected, including ones that moved
to a process group or session of their own (sby engines); the leader's group,
each descendant, and each group a descendant leads are signalled. Without `ps`
only the leader's group is signalled.

(sys.platform, not os.name, throughout -- mypy narrows the former, so each CI
platform only type-checks its own branch.)
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import weakref

# How long the tree gets to exit after the polite signal before SIGKILL.
_GRACE_S = 5.0

# Attribute on a Popen holding its job finalizer (Windows).
_JOB_ATTR = "_fpgazero_job"


def group_popen_kwargs() -> dict:
    """Popen kwargs that put the child in its own process group/session."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


# --- Windows Job Objects ------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JobObjectExtendedLimitInformation = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _set_kill_on_close(job: int, enabled: bool) -> bool:
        info = _ExtendedLimits()
        if enabled:
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        return bool(
            _kernel32.SetInformationJobObject(
                job,
                _JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        )

    def _create_job_for(pid: int) -> int | None:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        if not _set_kill_on_close(job, True):
            _kernel32.CloseHandle(job)
            return None
        hproc = _kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
        )
        if not hproc:
            _kernel32.CloseHandle(job)
            return None
        try:
            if not _kernel32.AssignProcessToJobObject(job, hproc):
                _kernel32.CloseHandle(job)
                return None
        finally:
            _kernel32.CloseHandle(hproc)
        return int(job)

    def _terminate_job(job: int) -> bool:
        return bool(_kernel32.TerminateJobObject(job, 1))

    def _release_job(job: int) -> None:
        # Clear kill-on-close first: closing our handle after a normal exit
        # must not take down a process the tool deliberately left running.
        _set_kill_on_close(job, False)
        _kernel32.CloseHandle(job)

else:

    def _create_job_for(pid: int) -> int | None:
        return None

    def _terminate_job(job: int) -> bool:
        return False

    def _release_job(job: int) -> None:
        return None


class _Job:
    """A job handle, closed exactly once (explicitly or when the Popen is
    garbage collected / at interpreter exit)."""

    def __init__(self, proc: subprocess.Popen, handle: int) -> None:
        self.handle = handle
        self._finalizer = weakref.finalize(proc, _release_job, handle)

    def release(self) -> None:
        self._finalizer()


def attach(proc: subprocess.Popen) -> None:
    """Put a just-started process in a Windows Job Object (no-op elsewhere).

    The job is created with KILL_ON_JOB_CLOSE, so if this server dies while
    the tool runs, Windows kills the tool's tree instead of orphaning it. The
    flag is cleared when the job is released after a normal exit (or when
    the Popen is collected / at interpreter exit), so a process the tool left
    running on purpose survives.

    A process the child starts in the few milliseconds between Popen and
    AssignProcessToJobObject is not in the job (Popen cannot start the child
    suspended); terminate_tree runs taskkill /T before terminating the job,
    which covers that case while the launcher is alive.
    """
    if sys.platform != "win32":
        return
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or getattr(proc, _JOB_ATTR, None) is not None:
        return
    try:
        handle = _create_job_for(pid)
    except OSError:
        handle = None
    if handle is not None:
        setattr(proc, _JOB_ATTR, _Job(proc, handle))


def release(proc: subprocess.Popen) -> None:
    """Release the process's job handle after it has exited (idempotent)."""
    job = getattr(proc, _JOB_ATTR, None)
    if isinstance(job, _Job):
        job.release()


def popen(cmd: list[str], **kwargs) -> subprocess.Popen:
    """subprocess.Popen in its own process group/session, attached to a job."""
    proc = subprocess.Popen(cmd, **group_popen_kwargs(), **kwargs)
    attach(proc)
    return proc


# --- POSIX process table ------------------------------------------------------


def _ps_table() -> dict[int, tuple[int, int]] | None:
    """pid -> (ppid, pgid) for every process, or None when ps is unusable."""
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid="],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    table: dict[int, tuple[int, int]] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            pid, ppid, pgid = (int(p) for p in parts)
        except ValueError:
            continue
        table[pid] = (ppid, pgid)
    return table or None


def _tree(root: int, table: dict[int, tuple[int, int]]) -> dict[int, int]:
    """pid -> pgid of the root, the members of its group, and all of their
    descendants (whatever group or session those moved to)."""
    children: dict[int, list[int]] = {}
    for pid, (ppid, _pgid) in table.items():
        children.setdefault(ppid, []).append(pid)
    seeds = [root, *(p for p, (_pp, pg) in table.items() if pg == root)]
    found: dict[int, int] = {}
    stack = [p for p in seeds if p in table]
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        found[pid] = table[pid][1]
        stack.extend(children.get(pid, ()))
    return found


if sys.platform == "win32":

    def _posix_terminate(proc: subprocess.Popen) -> None:
        raise NotImplementedError("POSIX only")

else:

    def _posix_terminate(proc: subprocess.Popen) -> None:
        import signal

        own = {os.getpid(), os.getpgrp()}
        leader = proc.pid  # start_new_session: the child leads its own group

        def collect() -> dict[int, int]:
            table = _ps_table()
            if table is None:
                return {}
            return {p: g for p, g in _tree(leader, table).items() if p not in own}

        # Every group a descendant was seen in. A descendant can fork into
        # its own group and exit during the grace period; its group (and the
        # survivors in it) must still be found and killed. A group ID can only
        # be reused once the group is empty, so a group is forgotten as soon
        # as it is seen empty (or owned by someone else): it is polled every
        # 50 ms, and reuse within that window would need the PID space to
        # wrap around.
        known_groups: set[int] = {leader}

        def prune_groups() -> None:
            for g in list(known_groups):
                try:
                    os.killpg(g, 0)
                except (ProcessLookupError, PermissionError):
                    known_groups.discard(g)

        def signal_all(targets: dict[int, int], sig: int) -> None:
            groups = known_groups | {g for p, g in targets.items() if g == p}
            for g in groups - own:
                try:
                    os.killpg(g, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            for p in targets:
                try:
                    os.kill(p, sig)
                except (ProcessLookupError, PermissionError):
                    pass

        def alive(targets: dict[int, int]) -> bool:
            proc.poll()  # reap the leader so it doesn't linger as a zombie
            prune_groups()
            if known_groups - own:
                return True
            for p in targets:
                try:
                    os.kill(p, 0)
                    return True
                except (ProcessLookupError, PermissionError):
                    continue
            return False

        targets = collect()  # before any signal: the tree is still linked
        known_groups.update(targets.values())
        signal_all(targets, signal.SIGTERM)
        if proc.poll() is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

        deadline = time.monotonic() + _GRACE_S
        while time.monotonic() < deadline:
            if not alive(targets):
                break
            time.sleep(0.05)
        else:
            # Re-snapshot for children started during the grace period; keep a
            # first-pass pid only if it still has the same group (not reused).
            prune_groups()
            table = _ps_table() or {}
            late = {p: g for p, g in _tree(leader, table).items() if p not in own}
            # Members of any group seen earlier, even if no longer linked to
            # the leader by parentage (their parent exited and they were
            # reparented).
            late.update(
                {
                    p: g
                    for p, (_pp, g) in table.items()
                    if g in known_groups and p not in own
                }
            )
            known_groups.update(late.values())
            kept = {p: g for p, g in targets.items() if p in table and table[p][1] == g}
            signal_all({**kept, **late}, signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=_GRACE_S)


def terminate_tree(proc: subprocess.Popen) -> None:
    """Terminate a process started with popen() / group_popen_kwargs() and all
    of its descendants.

    Windows: TerminateJobObject when attach() succeeded, else taskkill /T.
    POSIX: SIGTERM to the snapshotted tree; anything still alive after the
    grace period gets SIGKILL even when the leader itself already exited -- a
    descendant that ignores SIGTERM must not keep running (and writing to a
    log the caller now believes is complete).
    """
    if sys.platform == "win32":
        job = getattr(proc, _JOB_ATTR, None)
        # taskkill /T first, while the launcher is alive: it reaches a child
        # started before attach() put the launcher in the job. The job then
        # catches the rest, including descendants whose parent already exited.
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=_GRACE_S,
                )
            except (OSError, subprocess.SubprocessError):
                pass  # e.g. blocked by application control: the job still runs
        if isinstance(job, _Job):
            _terminate_job(job.handle)
        try:
            proc.wait(timeout=_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=_GRACE_S)
        release(proc)
        return
    _posix_terminate(proc)


def run_tree(
    cmd: list[str],
    *,
    timeout: float,
    cwd: str | None = None,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    """subprocess.run(cmd, capture_output=True, text=True, errors="replace",
    timeout=timeout) -- except that on timeout the whole process tree is
    terminated before TimeoutExpired is raised.

    FileNotFoundError propagates as with subprocess.run.
    """
    proc = popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        cwd=cwd,
        env=env,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_tree(proc)
        # The tree is gone, so the pipes reach EOF; collect what was written.
        try:
            stdout, stderr = proc.communicate(timeout=_GRACE_S)
        except (subprocess.TimeoutExpired, ValueError):
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
    except BaseException:
        terminate_tree(proc)
        raise
    release(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
