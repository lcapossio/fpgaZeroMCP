"""Process-tree termination gaps found in the round-4 pre-merge review.

- Windows: terminate_tree used `taskkill /PID <launcher> /T`, which walks the
  tree from a live PID. When the launcher (cmd.exe running vivado.bat) had
  already exited while a grandchild held the pipes, taskkill found nothing
  and the grandchild kept running -- and run_tree blocked on its pipes. The
  child is now put in a Job Object, which every descendant inherits.
- POSIX: only the launcher's process group was signalled. A descendant that
  moved to its own session or group (sby engines do) and ignored SIGTERM
  survived. The tree is now snapshotted from `ps` before signalling.

These use real processes. Each grandchild writes its PID to a file as a
readiness handshake, so no test depends on a fixed startup sleep.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from fpgazero_mcp.tools import proctree

_LAUNCH_AND_EXIT = """
import subprocess, sys
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
"""

# The launcher waits for the grandchild's handshake, then exits; the
# grandchild has its stdio detached, so it holds no pipe of ours.
_LAUNCH_DETACHED_AND_EXIT = """
import os, subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2]],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 60
while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:
    time.sleep(0.05)
"""

_LAUNCH_AND_STAY = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
time.sleep(120)
"""

_GRANDCHILD = """
import os, sys, time
{prelude}
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""


@pytest.fixture
def scratch_dir():
    """pytest.ini disables tmp_path (-p no:tmpdir)."""
    path = tempfile.mkdtemp(prefix="pytest_proctree_")
    try:
        yield Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _cmd(launcher: str, pidfile: Path, prelude: str = "") -> list[str]:
    return [
        sys.executable,
        "-c",
        launcher,
        _GRANDCHILD.format(prelude=prelude),
        str(pidfile),
    ]


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _read_pid(pidfile: Path, timeout: float = 30) -> int:
    assert _wait_for(pidfile.exists, timeout), "grandchild never started"
    return int(pidfile.read_text())


def _kill(pid: int) -> None:
    if not _alive(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
    except OSError:
        pass


def test_tree_follows_children_across_groups() -> None:
    # pid -> (ppid, pgid)
    table = {
        100: (1, 100),  # leader
        101: (100, 100),  # child in the leader's group
        102: (101, 102),  # grandchild that called setsid()
        103: (102, 102),  # its child
        200: (1, 100),  # group member reparented to init
        201: (200, 201),  # its child, in a group of its own
        300: (1, 300),  # unrelated
    }
    assert proctree._tree(100, table) == {
        100: 100,
        101: 100,
        102: 102,
        103: 102,
        200: 100,
        201: 201,
    }


def test_run_tree_kills_grandchild_after_launcher_exited(scratch_dir) -> None:
    """The launcher exits at once; its grandchild holds the pipes."""
    pidfile = scratch_dir / "pid"
    timeout = 8.0
    pid = None
    t0 = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proctree.run_tree(_cmd(_LAUNCH_AND_EXIT, pidfile), timeout=timeout)
        elapsed = time.monotonic() - t0
        pid = _read_pid(pidfile, timeout=5)
        assert _wait_for(lambda: not _alive(pid), 15), "grandchild outlived the timeout"
        # The old taskkill path also spent a further _GRACE_S draining pipes
        # the surviving grandchild still held.
        assert elapsed < timeout + proctree._GRACE_S - 1
    finally:
        if pid is not None:
            _kill(pid)


def test_terminate_tree_after_launcher_exited(scratch_dir) -> None:
    """The cancel_build path: popen()/attach(), launcher gone, grandchild runs."""
    pidfile = scratch_dir / "pid"
    proc = proctree.popen(
        _cmd(_LAUNCH_AND_EXIT, pidfile),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid = _read_pid(pidfile)
    try:
        proc.wait(timeout=30)  # the launcher has exited
        if sys.platform != "win32":
            pytest.skip(
                "POSIX cannot find a descendant once its launcher exited "
                "unless it stayed in the launcher's group"
            )
        proctree.terminate_tree(proc)
        assert _wait_for(lambda: not _alive(pid), 15), "grandchild survived cancel"
    finally:
        _kill(pid)


def test_normal_exit_leaves_detached_child_running(scratch_dir) -> None:
    """Releasing the job after a normal exit must not kill a process the tool
    deliberately left running (KILL_ON_JOB_CLOSE is cleared first)."""
    import gc

    pidfile = scratch_dir / "pid"
    result = proctree.run_tree(_cmd(_LAUNCH_DETACHED_AND_EXIT, pidfile), timeout=60)
    pid = _read_pid(pidfile, timeout=5)
    try:
        assert result.returncode == 0
        gc.collect()
        time.sleep(0.5)
        assert _alive(pid), "detached child killed when the job was released"
    finally:
        _kill(pid)


def test_build_manager_attaches_job(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools import build_manager

    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(scratch_dir))
    monkeypatch.setattr(
        build_manager, "_resolve_executable", lambda cmd, _path: (cmd, None)
    )
    attached = []
    monkeypatch.setattr(build_manager, "attach", attached.append)
    real_popen = subprocess.Popen

    def popen(_cmd, **kwargs):
        return real_popen([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(build_manager.subprocess, "Popen", popen)
    result = build_manager.BuildManager().start(["yosys", "-V"])
    assert result["success"], result
    assert len(attached) == 1 and isinstance(attached[0], real_popen)
    attached[0].wait(timeout=30)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and signals")
def test_terminate_tree_kills_setsid_descendant_ignoring_sigterm(
    monkeypatch, scratch_dir
) -> None:
    monkeypatch.setattr(proctree, "_GRACE_S", 0.5)
    pidfile = scratch_dir / "pid"
    prelude = (
        "import signal; os.setsid(); signal.signal(signal.SIGTERM, signal.SIG_IGN)"
    )
    proc = proctree.popen(
        _cmd(_LAUNCH_AND_STAY, pidfile, prelude),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    pid = _read_pid(pidfile)
    try:
        assert os.getpgid(pid) != proc.pid  # really left the launcher's group
        proctree.terminate_tree(proc)
        assert proc.poll() is not None
        assert _wait_for(lambda: not _alive(pid), 15), (
            "descendant in its own session survived terminate_tree"
        )
    finally:
        _kill(pid)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_terminate_tree_without_ps_falls_back_to_group(monkeypatch) -> None:
    monkeypatch.setattr(proctree, "_ps_table", lambda: None)
    proc = proctree.popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
    )
    proctree.terminate_tree(proc)
    assert proc.poll() is not None


# The descendant leaves the launcher's group with setsid(); on SIGTERM it
# starts a child in its own group and exits. That child is linked to the
# launcher by neither parentage nor group, only by the group seen earlier.
_SPAWN_ON_TERM_AND_EXIT = """
import os, signal, subprocess, sys, time
os.setsid()
def on_term(*_):
    subprocess.Popen(
        [sys.executable, "-c",
         "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
         "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(120)",
         sys.argv[1] + ".late"],
    )
    deadline = time.monotonic() + 30
    while not os.path.exists(sys.argv[1] + ".late") and time.monotonic() < deadline:
        time.sleep(0.02)
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and signals")
def test_terminate_tree_kills_late_member_of_a_seen_group(
    monkeypatch, scratch_dir
) -> None:
    monkeypatch.setattr(proctree, "_GRACE_S", 1.0)
    pidfile = scratch_dir / "pid"
    proc = proctree.popen(
        [sys.executable, "-c", _LAUNCH_AND_STAY, _SPAWN_ON_TERM_AND_EXIT, str(pidfile)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    first = _read_pid(pidfile)
    late_file = Path(str(pidfile) + ".late")
    late = None
    try:
        proctree.terminate_tree(proc)
        assert _wait_for(late_file.exists, 10), "descendant never forked on SIGTERM"
        late = int(late_file.read_text())
        assert _wait_for(lambda: not _alive(late), 15), (
            "child started during the grace period survived terminate_tree"
        )
    finally:
        _kill(first)
        if late is not None:
            _kill(late)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job termination")
def test_windows_terminate_runs_taskkill_before_the_job(monkeypatch) -> None:
    """A child started before attach() is outside the job; taskkill /T, run
    while the launcher is alive, is what reaches it."""
    calls: list[str] = []

    class FakeProc:
        pid = 4242
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            self.returncode = 1
            return 1

        def kill(self):
            pass

    proc = FakeProc()
    setattr(proc, proctree._JOB_ATTR, proctree._Job.__new__(proctree._Job))
    getattr(proc, proctree._JOB_ATTR).handle = 1
    monkeypatch.setattr(
        proctree.subprocess, "run", lambda cmd, **_k: calls.append(cmd[0])
    )
    monkeypatch.setattr(
        proctree, "_terminate_job", lambda _h: calls.append("job") or True
    )
    monkeypatch.setattr(proctree, "release", lambda _p: None)
    proctree.terminate_tree(proc)
    assert calls == ["taskkill", "job"]
