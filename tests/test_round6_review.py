# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Regressions for defects found in the review of the round-4 follow-up fixes.

The formal cases were also reproduced with real sby + z3: before the fix,
each returned a false PASS.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_SBY_PASS = "SBY 13:37:02 [design] DONE (PASS, rc=0)\n"
_SBY_ERROR = "SBY 13:37:02 [design] DONE (ERROR, rc=16)\n"


@pytest.fixture
def scratch_dir(monkeypatch):
    """pytest.ini disables tmp_path (-p no:tmpdir)."""
    path = tempfile.mkdtemp(prefix="pytest_round6_")
    monkeypatch.setenv("FPGAZERO_ALLOWED_DIRS", path)
    monkeypatch.setenv("FPGAZERO_DATA_DIR", path)
    try:
        yield Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _fake_sby(monkeypatch, stdout: str, captured: dict, during=None):
    from fpgazero_mcp.tools import proctree

    def fake_run(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        captured["sby"] = (cwd / "design.sby").read_text(encoding="utf-8")
        captured["cwd"] = cwd
        if during is not None:
            during(cwd)
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(proctree, "run_tree", fake_run)


def _project(root: Path, files: dict[str, str], filelist: str) -> Path:
    proj = root / "proj"
    for rel, text in files.items():
        path = proj / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (proj / "files.f").write_text(filelist, encoding="utf-8")
    return proj


# --- formal: every listed file is compiled ------------------------------------


def test_listed_header_is_compiled_in_listed_order(monkeypatch, scratch_dir) -> None:
    """A listed .h that defines a macro enabling an assertion must be read
    (before the files that use it); skipping it proved a false property."""
    from fpgazero_mcp.tools.formal import formal_verify

    proj = _project(
        scratch_dir,
        {"checks.h": "`define CHECK\n", "top.v": "module top; endmodule\n"},
        "checks.h\ntop.v\n",
    )
    cap: dict = {}
    staged: list[bool] = []
    _fake_sby(
        monkeypatch,
        _SBY_PASS,
        cap,
        lambda cwd: staged.append((cwd / "_fz_hdr0" / "checks.h").is_file()),
    )
    formal_verify(project_dir=str(proj), top_module="top")
    reads = [
        line.split()[-1] for line in cap["sby"].splitlines() if line.startswith("read ")
    ]
    assert reads == ["_fz_hdr0/checks.h", "top.v"]
    files = cap["sby"].split("[files]")[1].split("\n")
    assert "_fz_hdr0/checks.h _fz_hdr0/checks.h" in files
    assert staged == [True]


def test_listed_header_dir_stays_behind_later_source_dirs(
    monkeypatch, scratch_dir
) -> None:
    """config/defs.h, src/top.v, lib/other.v: top.v's `include "cfg.h" must
    find lib/cfg.h before config/cfg.h, as when headers were not compiled.
    Putting config/ first turned a real FAIL into PASS."""
    from fpgazero_mcp.tools.formal import formal_verify

    proj = _project(
        scratch_dir,
        {
            "config/defs.h": "",
            "config/cfg.h": "",
            "lib/cfg.h": "`define CHECK\n",
            "src/top.v": '`include "cfg.h"\nmodule top; endmodule\n',
            "lib/other.v": "module other; endmodule\n",
        },
        "config/defs.h\nsrc/top.v\nlib/other.v\n",
    )

    def real(p) -> str:
        return os.path.normcase(os.path.realpath(p))

    order: list[str] = []

    def during(cwd: Path) -> None:
        # Resolved mid-run: a dir with whitespace is passed as an alias link
        # relative to <workspace>/design/src, removed after the run.
        sby = (cwd / "design.sby").read_text(encoding="utf-8")
        for line in sby.splitlines():
            if line.startswith("read ") and line.split()[-1] == "top.v":
                order.extend(
                    real(cwd / "design" / "src" / w[2:])
                    for w in line.split()
                    if w.startswith("-I")
                )

    _fake_sby(monkeypatch, _SBY_PASS, {}, during)
    formal_verify(project_dir=str(proj), top_module="top")
    assert order, "no read line for top.v"
    assert order.index(real(proj / "lib")) < order.index(real(proj / "config"))


def test_flattened_caret_pattern_clash_is_refused(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools.formal import formal_verify

    proj = _project(
        scratch_dir,
        {"a/core[^a].v": "\n", "b/coreb.v": "\n", "top.v": "module top; endmodule\n"},
        "a/core[^a].v\nb/coreb.v\ntop.v\n",
    )
    cap: dict = {}
    _fake_sby(monkeypatch, _SBY_PASS, cap)
    r = formal_verify(project_dir=str(proj), top_module="top")
    assert r["error_code"] == "invalid_input", r
    assert "coreb.v" in r["error"]
    assert "sby" not in cap


@pytest.mark.skipif(sys.platform == "win32", reason="':' is not allowed in names")
def test_posix_bracket_class_is_refused(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools.formal import formal_verify

    proj = _project(
        scratch_dir,
        {
            "core[[:digit:]].v": "\n",
            "core7.v": "\n",
            "top.v": "module top; endmodule\n",
        },
        "core[[:digit:]].v\ncore7.v\ntop.v\n",
    )
    cap: dict = {}
    _fake_sby(monkeypatch, _SBY_PASS, cap)
    r = formal_verify(project_dir=str(proj), top_module="top")
    assert r["error_code"] == "invalid_input", r
    assert "sby" not in cap


def test_posix_bracket_forms_are_detected() -> None:
    from fpgazero_mcp.tools.sources import glob_syntax_error

    for bad in ("core[[:digit:]].v", "x/[[=a=]]/t.v", "c[[.-.]].v"):
        assert glob_syntax_error(bad), bad
    for ok in ("core[0].v", "core[^a].v", "core[!a].v", "plain.v"):
        assert glob_syntax_error(ok) is None, ok


def test_empty_aiw_from_an_engine_error_is_not_published(
    monkeypatch, scratch_dir
) -> None:
    from fpgazero_mcp.tools.formal import formal_verify

    def during(cwd: Path) -> None:
        witness = cwd / "design" / "engine_0" / "trace.aiw"
        witness.parent.mkdir(parents=True)
        witness.write_bytes(b"")

    _fake_sby(monkeypatch, _SBY_ERROR, {}, during)
    r = formal_verify(
        code="module top(input clk); endmodule\n", mode="live", engine="aiger-suprove"
    )
    assert not r.get("traces"), r


def test_vhdl_does_not_need_include_links(monkeypatch, scratch_dir) -> None:
    """GHDL takes no -I, so an unlinkable directory must not block VHDL."""
    from fpgazero_mcp.tools import formal

    monkeypatch.setattr(formal, "_alias_dir", lambda *a: None)
    proj = scratch_dir / "my proj"
    proj.mkdir()
    (proj / "top.vhd").write_text(
        "entity top is end; architecture a of top is begin end;\n", encoding="utf-8"
    )
    cap: dict = {}
    _fake_sby(monkeypatch, _SBY_PASS, cap)
    r = formal.formal_verify(project_dir=str(proj), top_module="top", language="vhdl")
    assert r.get("error_code") != "invalid_input", r
    assert "sby" in cap


# --- Vivado timing verdicts ---------------------------------------------------


def _inter_clock_table(rows: list[tuple[str, str, str]]) -> str:
    out = [
        "-" * 60,
        "| Inter Clock Table",
        "| -----------------",
        "-" * 60,
        "",
        f"{'From Clock':<14}{'To Clock':<14}{'WNS(ns)':>11}  {'TNS(ns)':>11}",
        f"{'----------':<14}{'--------':<14}{'-------':>11}  {'-------':>11}",
    ]
    for src, dst, wns in rows:
        out.append(f"{src:<14}{dst:<14}{wns:>11}  {'-0.500':>11}")
    out += ["", "", "-" * 60, "| Other Path Groups Table", ""]
    return "\n".join(out) + "\n"


def test_failing_crossing_hidden_by_worse_intra_slack_is_unknown() -> None:
    """Two 10 ns clocks with intra slack -1 and 0 (both fmax > 90 MHz); a
    crossing misses its fixed requirement by 0.5 ns. Global WNS equals the
    worst intra slack, so only the Inter Clock Table shows the failure."""
    from test_round4_parent import _clock_tables

    from fpgazero_mcp.tools.vivado import _parse_timing, evaluate_target

    log = _clock_tables(
        [("clk_a", 10.0, "-1.000", "0.100"), ("clk_b", 10.0, "0.000", "0.100")]
    ).replace("| Inter Clock Table\n", "")
    log += _inter_clock_table([("clk_a", "clk_b", "-0.500")])
    timing = _parse_timing(log, None)
    assert timing["failing_cross_paths"] == ["clk_a -> clk_b (-0.5 ns)"]
    evaluate_target(timing, 90.0)
    assert timing["meets_target"] is None
    assert "between clocks" in timing["target_note"]


def test_passing_crossing_keeps_the_per_clock_verdict() -> None:
    from test_round4_parent import _clock_tables

    from fpgazero_mcp.tools.vivado import _parse_timing, evaluate_target

    log = _clock_tables(
        [("clk_a", 10.0, "1.000", "0.100"), ("clk_b", 10.0, "2.000", "0.100")]
    ).replace("| Inter Clock Table\n", "")
    log += _inter_clock_table([("clk_a", "clk_b", "0.300")])
    timing = _parse_timing(log, None)
    assert "failing_cross_paths" not in timing
    evaluate_target(timing, 100.0)
    assert timing["meets_target"] is True


def test_real_log_inter_clock_tables_parse_empty() -> None:
    from fpgazero_mcp.tools.vivado import _failing_cross_paths, _report_table

    log = (
        Path(__file__).parent / "fixtures" / "logs" / "vivado_2025.2_uart_tx_impl.log"
    ).read_text(encoding="utf-8", errors="replace")
    assert _report_table(log, "Inter Clock Table") == []
    assert _failing_cross_paths(log) == []
    assert _report_table(log, "Intra Clock Table")[0]["WNS(ns)"] == "6.668"


def test_target_is_compared_before_rounding() -> None:
    """20 ns, WNS -0.001: 49.9975 MHz rounds to 50.0 but misses 50 MHz."""
    from test_round4_parent import _clock_tables

    from fpgazero_mcp.tools.vivado import _parse_timing, evaluate_target

    timing = _parse_timing(_clock_tables([("clk", 20.0, "-0.001", "0.100")]), None)
    assert timing["max_freq_mhz"] == 50.0
    assert timing["meets_timing"] is False
    evaluate_target(timing, 50.0)
    assert timing["meets_target"] is False


# --- process trees ------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_group_seen_empty_is_never_signalled_again(monkeypatch) -> None:
    """A known group that empties may have its ID reused by an unrelated
    group before the final sweep; that group must not be killed."""
    import signal

    from fpgazero_mcp.tools import proctree

    monkeypatch.setattr(proctree, "_GRACE_S", 0.3)
    leader, old_group = 4000, 4100
    state = {"reused": False}
    signalled: list[tuple[str, int, int]] = []

    def ps_table():
        if not state["reused"]:
            return {leader: (1, leader), 4101: (leader, old_group)}
        # old_group emptied and was reused by an unrelated process tree.
        return {leader: (1, leader), 4100: (1, 4100), 4200: (4100, 4100)}

    def killpg(g, sig):
        signalled.append(("pg", g, sig))
        if g == old_group and sig == 0 and not state["reused"]:
            state["reused"] = True  # seen empty right now
            raise ProcessLookupError
        if g == leader and sig in (0, signal.SIGTERM):
            return  # the leader group survives SIGTERM
        if sig == 0 and g != leader:
            raise ProcessLookupError

    def kill(p, sig):
        signalled.append(("p", p, sig))

    class FakeProc:
        pid = leader
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(proctree, "_ps_table", ps_table)
    monkeypatch.setattr(proctree.os, "killpg", killpg)
    monkeypatch.setattr(proctree.os, "kill", kill)
    proctree._posix_terminate(FakeProc())
    killed = {(kind, n) for kind, n, sig in signalled if sig == signal.SIGKILL}
    assert ("pg", old_group) not in killed
    assert ("p", 4200) not in killed and ("p", 4100) not in killed
    assert ("pg", leader) in killed


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job termination")
def test_job_is_terminated_when_taskkill_cannot_run(monkeypatch) -> None:
    from fpgazero_mcp.tools import proctree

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
    job = proctree._Job.__new__(proctree._Job)
    job.handle = 1
    setattr(proc, proctree._JOB_ATTR, job)

    def blocked(cmd, **_k):
        raise PermissionError("blocked by policy")

    monkeypatch.setattr(proctree.subprocess, "run", blocked)
    monkeypatch.setattr(
        proctree, "_terminate_job", lambda _h: calls.append("job") or True
    )
    monkeypatch.setattr(proctree, "release", lambda _p: None)
    proctree.terminate_tree(proc)
    assert calls == ["job"]


# --- build log cleanup --------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_unlocked_build_log_survives_a_later_successful_lock(scratch_dir) -> None:
    """The build could not lock its log (transient ENOLCK); a later cleanup
    that can lock it must still not delete a recently written log."""
    from fpgazero_mcp.tools import build_manager as bm

    log = scratch_dir / "abcd1234.log"
    log.write_text("still running\n")
    bm._nolock_marker(log).touch()
    assert bm._unlink_unless_locked(log) is False
    assert log.exists()
    stale = time.time() - bm._UNLOCKED_IDLE_S - 60
    os.utime(log, (stale, stale))
    assert bm._unlink_unless_locked(log) is True
    assert not log.exists() and not bm._nolock_marker(log).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_read_only_log_can_still_be_cleaned_up(scratch_dir) -> None:
    from fpgazero_mcp.tools import build_manager as bm

    log = scratch_dir / "old.log"
    log.write_text("done\n")
    log.chmod(0o444)
    if os.access(log, os.W_OK):
        pytest.skip("running as root: permissions are not enforced")
    assert bm._unlink_unless_locked(log) is True
    assert not log.exists()


# --- place and route ----------------------------------------------------------


class _Proc:
    def __init__(self, rc: int = 0, out: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


def _pnr(work_dir: Path | None, **kw):
    from fpgazero_mcp.tools import pnr

    return pnr.place_and_route(
        code="module top(input clk); endmodule",
        top_module="top",
        target="ice40",
        device="up5k",
        package="sg48",
        work_dir=str(work_dir) if work_dir else None,
        **kw,
    )


def test_timeout_before_routing_keeps_the_previous_routed_output(
    monkeypatch, scratch_dir
) -> None:
    def fake_run(cmd, **kwargs):
        if cmd[0] == "yosys":
            # Not parsed from the script: a path with spaces is quoted there.
            (scratch_dir / "netlist.json").write_text("{}", encoding="utf-8")
            time.sleep(2.2)  # synthesis uses up the whole budget
            return _Proc()
        raise AssertionError("nextpnr must not run")

    previous = scratch_dir / "out.asc"
    previous.write_text(".comment previous build\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", fake_run)
    r = _pnr(scratch_dir, timeout=2)
    assert r["error_code"] == "timeout", r
    assert previous.read_text(encoding="utf-8") == ".comment previous build\n"


def test_sub_second_budget_left_still_runs(monkeypatch, scratch_dir) -> None:
    """With timeout=1, a few ms of setup must not end the build."""
    seen: list = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd[0], kwargs.get("timeout")))
        if cmd[0] == "yosys":
            script = Path(cmd[cmd.index("-s") + 1]).read_text(encoding="utf-8")
            netlist = next(t for t in script.split() if t.endswith("netlist.json"))
            Path(netlist).write_text("{}", encoding="utf-8")
            return _Proc()
        Path(cmd[cmd.index("--asc") + 1]).write_text(".comment x\n", encoding="utf-8")
        return _Proc(0, "Max frequency for clock 'clk': 50.00 MHz\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = _pnr(None, timeout=1)
    assert r.get("error_code") != "timeout", r
    assert seen and seen[0] == ("yosys", 1)


@pytest.mark.parametrize("arg", ["-fr", "-vfr", "-rlrun.log", "-qr"])
def test_short_groups_that_randomize_the_seed(arg) -> None:
    from fpgazero_mcp.tools.pnr import has_nextpnr_seed_arg

    assert has_nextpnr_seed_arg([arg])


@pytest.mark.parametrize("arg", ["-lrouter.log", "-orouter=router2", "-v", "-f"])
def test_short_groups_that_do_not(arg) -> None:
    from fpgazero_mcp.tools.pnr import has_nextpnr_seed_arg

    assert not has_nextpnr_seed_arg([arg])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_filesystem_without_flock_fails_fast_instead_of_running_unguarded(
    monkeypatch, scratch_dir
) -> None:
    """Without the file lock another server could build in the same
    work_dir, so the build is refused (promptly, not after the timeout)."""
    import errno
    import fcntl

    from fpgazero_mcp.tools import pnr

    def unsupported(_fd, op):
        if op & fcntl.LOCK_UN:
            return
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    t0 = time.monotonic()
    with pnr._work_dir_lock(str(scratch_dir), 5) as lock_err:
        assert lock_err and "Could not lock work_dir" in lock_err
    assert time.monotonic() - t0 < 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_transient_enolck_is_retried_not_skipped(monkeypatch, scratch_dir) -> None:
    import errno
    import fcntl

    from fpgazero_mcp.tools import pnr

    real_flock = fcntl.flock
    calls = {"n": 0}

    def flaky(fd, op):
        if not op & fcntl.LOCK_UN:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise OSError(errno.ENOLCK, "No locks available")
        return real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", flaky)
    with pnr._work_dir_lock(str(scratch_dir), 5) as lock_err:
        assert lock_err is None
    assert calls["n"] == 3

    # Still failing at the deadline: refused as busy, never run unlocked.
    calls["n"] = -1000
    with pnr._work_dir_lock(str(scratch_dir), 0.2) as lock_err:
        assert lock_err and "busy" in lock_err


# --- programming --------------------------------------------------------------


def test_svf_via_base64_is_programmed_as_svf(monkeypatch) -> None:
    import base64

    from fpgazero_mcp.tools import program

    svf = b"// Created using Project Trellis ecppack\n\nHDR\t0;\nHIR\t0;\nSIR 8 TDI (E0);\n"
    calls: list = []

    def fake_run(cmd, **_k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(program.subprocess, "run", fake_run)
    r = program.program_fpga(
        target="ecp5", bitstream_b64=base64.b64encode(svf).decode()
    )
    assert r["success"], r
    assert calls[0][-1].endswith(".svf")


def test_routed_text_via_base64_is_still_refused() -> None:
    import base64

    from fpgazero_mcp.tools import program

    r = program.program_fpga(
        target="ecp5", bitstream_b64=base64.b64encode(b".device LFE5U\n").decode()
    )
    assert r["error_code"] == "invalid_input"
