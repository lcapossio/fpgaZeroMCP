# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Regression tests for the fourth pre-merge review round.

Covers: Vivado multi-clock target evaluation and close_timing's unknown
verdict, JSON-RPC id validation, stdin handling when embedded, build-log
catch-up mid-line, cross-server log cleanup, build-control responsiveness,
and generate_ip instance names.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


@pytest.fixture
def scratch_dir():
    """pytest.ini disables tmp_path (-p no:tmpdir)."""
    path = tempfile.mkdtemp(prefix="pytest_round4_")
    try:
        yield Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --- Vivado: per-clock fmax and the target verdict ---------------------------


def _clock_tables(clocks: list[tuple[str, float, str, str]]) -> str:
    """A report_timing_summary excerpt: (name, period, wns, whs) per clock.

    The Clock Summary is left-aligned and the Intra Clock Table
    right-aligned, as Vivado prints them; an empty wns means no setup paths.
    """
    wns_vals = [float(w) for _, _, w, _ in clocks if w]
    whs_vals = [float(h) for _, _, _, h in clocks if h]
    out = [
        "------------------------------------------------------------",
        "| Design Timing Summary",
        "| ---------------------",
        "------------------------------------------------------------",
        "",
        "    WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints"
        "      WHS(ns)      THS(ns)",
        "    -------      -------  ---------------------  -------------------"
        "      -------      -------",
        f"{min(wns_vals):>11.3f}{0:>13.3f}{0:>23}{26:>21}"
        f"{min(whs_vals):>13.3f}{0:>13.3f}",
        "",
        "",
        "------------------------------------------------------------",
        "| Clock Summary",
        "| -------------",
        "------------------------------------------------------------",
        "",
        f"{'Clock':<8}{'Waveform(ns)':<19}{'Period(ns)':<16}Frequency(MHz)",
        f"{'-----':<8}{'------------':<19}{'----------':<16}--------------",
    ]
    for name, period, _, _ in clocks:
        wave = "{0.000 %.3f}" % (period / 2)
        out.append(f"{name:<8}{wave:<19}{period:<16.3f}{1000 / period:.3f}")
    out += [
        "",
        "",
        "------------------------------------------------------------",
        "| Intra Clock Table",
        "| -----------------",
        "------------------------------------------------------------",
        "",
        f"{'Clock':<18}{'WNS(ns)':>7}  {'TNS(ns)':>7}  {'WHS(ns)':>7}  {'THS(ns)':>7}",
        f"{'-----':<18}{'-------':>7}  {'-------':>7}  {'-------':>7}  {'-------':>7}",
    ]
    for name, _, wns, whs in clocks:
        tns = "0.000" if wns else ""
        ths = "0.000" if whs else ""
        out.append(f"{name:<18}{wns:>7}  {tns:>7}  {whs:>7}  {ths:>7}")
    out += ["", "", "-" * 60, "| Inter Clock Table", ""]
    return "\n".join(out) + "\n"


ROUTED = (
    "Command: synth_design -top top -part xc7a35tcpg236-1\n"
    "synth_design completed successfully\n"
    "Command: route_design\n"
    "route_design completed successfully\n"
)
TWO_CLOCKS_XDC = (
    "create_clock -period 10 [get_ports clk_a]\n"
    "create_clock -period 10 [get_ports clk_b]\n"
)


def _fake_vivado(monkeypatch, stdout: str) -> None:
    import fpgazero_mcp.tools.vivado as vv

    monkeypatch.setattr(vv.shutil, "which", lambda _cmd: "vivado")

    def fake_run(cmd, **kwargs):
        with open(os.path.join(os.path.dirname(cmd[-1]), "out.bit"), "wb") as f:
            f.write(b"bit")
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(vv.proctree, "run_tree", fake_run)


def test_clock_tables_are_parsed_per_clock() -> None:
    from fpgazero_mcp.tools.vivado import _parse_timing

    log = ROUTED + _clock_tables(
        [("clk_a", 10.0, "6.000", "0.100"), ("clk_b", 10.0, "4.000", "0.200")]
    )
    timing = _parse_timing(log, None)
    assert timing["clocks"]["clk_a"]["max_freq_mhz"] == 250.0
    assert timing["clocks"]["clk_b"]["max_freq_mhz"] == pytest.approx(166.67)
    assert "max_freq_mhz" not in timing  # no single fmax for two clocks


def test_clock_without_paths_does_not_block_single_clock_fmax() -> None:
    from fpgazero_mcp.tools.vivado import _parse_timing

    # clk_io is constrained but has no setup paths: its WNS cell is blank.
    log = ROUTED + _clock_tables(
        [("clk", 10.0, "6.000", "0.100"), ("clk_io", 40.0, "", "0.300")]
    )
    timing = _parse_timing(log, None)
    assert timing["max_freq_mhz"] == 250.0
    assert timing["period_ns"] == 10.0
    assert "max_freq_mhz" not in timing["clocks"]["clk_io"]


def test_real_log_fmax_comes_from_its_clock_table() -> None:
    from fpgazero_mcp.tools.vivado import _parse_timing

    log = (
        Path(__file__).parent / "fixtures" / "logs" / "vivado_2025.2_uart_tx_impl.log"
    ).read_text(encoding="utf-8")
    timing = _parse_timing(log, None)  # no XDC period needed
    assert timing["clocks"] == {
        "clk": {
            "period_ns": 10.0,
            "wns_ns": 6.668,
            "max_freq_mhz": 300.12,
            "whs_ns": 0.169,
        }
    }
    assert timing["max_freq_mhz"] == 300.12


def test_trailing_xdc_comment_does_not_hide_the_clock_period() -> None:
    from fpgazero_mcp.tools.vivado import _xdc_clock_period

    xdc = "create_clock -period 10 [get_ports clk] ;# create_clock -period 2 clk2\n"
    assert _xdc_clock_period(xdc) == 10.0


@pytest.mark.parametrize(
    ("target", "expected"),
    [(100.0, True), (200.0, None), (300.0, False)],
)
def test_two_clock_target_verdict(monkeypatch, scratch_dir, target, expected) -> None:
    from fpgazero_mcp.tools.pnr import place_and_route

    log = ROUTED + _clock_tables(
        [("clk_a", 10.0, "6.000", "0.100"), ("clk_b", 10.0, "4.000", "0.200")]
    )
    _fake_vivado(monkeypatch, log)
    result = place_and_route(
        code="module top; endmodule",
        top_module="top",
        target="xilinx",
        device="xc7a35tcpg236-1",
        target_mhz=target,
        work_dir=str(scratch_dir),
        constraints=TWO_CLOCKS_XDC,
    )
    assert result["success"], result
    assert result["timing"]["meets_target"] is expected
    if expected is None:
        assert "ambiguous" in result["timing"]["target_note"]


@pytest.mark.parametrize(
    ("target", "closed"),
    [(100.0, True), (200.0, None), (300.0, False)],
)
def test_close_timing_two_clock_verdict(
    monkeypatch, scratch_dir, target, closed
) -> None:
    """Met with two clocks used to report closed=False (a definite miss)."""
    from fpgazero_mcp.tools.timing import close_timing

    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(scratch_dir))
    log = ROUTED + _clock_tables(
        [("clk_a", 10.0, "6.000", "0.100"), ("clk_b", 10.0, "4.000", "0.200")]
    )
    _fake_vivado(monkeypatch, log)
    out = close_timing(
        code="module top; endmodule",
        top_module="top",
        target="xilinx",
        device="xc7a35tcpg236-1",
        backend="vivado",
        target_mhz=target,
        constraints=TWO_CLOCKS_XDC,
        max_attempts=1,
    )
    assert out["success"] is True, out.get("error")
    assert out["closed"] is closed
    if closed is None:
        assert out["summary"].startswith(f"Could not tell whether {target} MHz")


# --- JSON-RPC ids -------------------------------------------------------------


def _run_server(monkeypatch, lines: list[str], srv=None) -> list:
    from fpgazero_mcp.mcp_lite import Server

    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    asyncio.run((srv or Server("t")).run())
    return [json.loads(x) for x in out.getvalue().splitlines()]


@pytest.mark.parametrize("bad_id", [True, False, 1.5, [1], {"a": 1}])
def test_invalid_request_ids_are_rejected(monkeypatch, bad_id) -> None:
    replies = _run_server(
        monkeypatch, [json.dumps({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})]
    )
    assert len(replies) == 1
    assert replies[0]["error"]["code"] == -32600
    assert replies[0]["id"] is None


def test_boolean_request_id_does_not_cancel_integer_request(monkeypatch) -> None:
    from fpgazero_mcp.mcp_lite import Server

    srv = Server("t")
    loop = asyncio.new_event_loop()
    try:
        task = loop.create_future()
        srv._track(1, task)
        srv._cancel_request(True)
        assert not task.cancelled()
        srv._cancel_request(1)
        assert task.cancelled()
    finally:
        loop.close()


# --- stdin when embedded ------------------------------------------------------


def test_embedded_stdin_keeps_buffered_requests(monkeypatch) -> None:
    """A caller that read a preamble line must not lose the buffered ping."""
    from fpgazero_mcp.mcp_lite import Server

    data = b'preamble\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
    stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
    assert stdin.readline() == "preamble\n"  # buffers the rest in the wrapper
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", out)
    asyncio.run(Server("t").run())
    assert json.loads(out.getvalue()) == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_strict_stdin_already_read_still_answers_bad_bytes(monkeypatch) -> None:
    """reconfigure() is refused after a read; a bad byte must not end the loop."""
    from fpgazero_mcp.mcp_lite import Server

    data = b'preamble\n{"jsonrpc":"2.0","id":8,"method":"ping"}\n'
    stdin = io.TextIOWrapper(io.BytesIO(data), encoding="ascii")
    stdin.readline()
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", out)
    asyncio.run(Server("t").run())
    assert json.loads(out.getvalue()) == {"jsonrpc": "2.0", "id": 8, "result": {}}


# --- build log catch-up that ends mid-line ------------------------------------


def test_catchup_ending_mid_line_drops_that_lines_continuation(
    monkeypatch, scratch_dir
) -> None:
    from fpgazero_mcp.tools.build_manager import BuildRecord

    monkeypatch.setattr(BuildRecord, "_PARSE_MAX_CATCHUP_BYTES", 500)
    monkeypatch.setattr(BuildRecord, "_PARSE_HEAD_BYTES", 50)
    log = scratch_dir / "b.log"
    # The writer is in the middle of a 600-byte line: the catch-up resume
    # point falls inside it and readline() stops at EOF without a newline.
    log.write_bytes(("y" * 99 + "\n").encode() * 20 + b"p" * 600)
    rec = BuildRecord(
        build_id="x", label="", cmd=[], log_path=str(log), work_dir=".", start_time=0.0
    )
    assert rec.build_info()["errors"] == 0
    with open(log, "ab") as f:
        f.write(b"ERROR: rest of the long line\nWARNING: [X 1-1] real\n")
    info = rec.build_info()
    assert info["errors"] == 0
    assert info["warnings"] == 1


# --- log cleanup across servers -----------------------------------------------


def test_cleanup_skips_a_log_another_server_is_writing(
    monkeypatch, scratch_dir
) -> None:
    """Another server's running build: not in this process's _active_logs."""
    import fpgazero_mcp.tools.build_manager as bm
    from fpgazero_mcp.tools.build_manager import BuildManager

    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(scratch_dir))
    # The allowlist only takes `python -m`; the command is not under test.
    monkeypatch.setattr(bm, "_validate_build_cmd", lambda _cmd: None)
    mgr = BuildManager()
    ready = scratch_dir / "ready"
    code = (
        "import sys, time, pathlib; print('hello', flush=True); "
        "pathlib.Path(sys.argv[1]).write_text('x'); time.sleep(30)"
    )
    started = mgr.start(
        [sys.executable, "-c", code, str(ready)], work_dir=str(scratch_dir)
    )
    assert started["success"], started
    log_path = Path(started["log_path"])
    try:
        for _ in range(200):
            if ready.exists():
                break
            threading.Event().wait(0.05)
        assert ready.exists()
        # Forget it locally, as a second server process would not know it.
        BuildManager._active_logs.discard(log_path.resolve())
        BuildManager._active_logs.discard(log_path)
        BuildManager.cleanup_logs(max_age_days=0, max_total_mb=0)
        assert log_path.exists()
    finally:
        mgr.cancel(started["build_id"])


# --- build control is not starved by long tool calls --------------------------


def test_cancel_build_runs_while_the_default_pool_is_busy(monkeypatch) -> None:
    from fpgazero_mcp import server

    release = threading.Event()
    occupied = threading.Event()
    monkeypatch.setattr(
        server._builds(), "cancel", lambda build_id: {"cancelled": build_id}
    )

    def long_tool() -> None:
        occupied.set()
        release.wait(10)

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        busy = asyncio.ensure_future(asyncio.to_thread(long_tool))
        # The only default worker must really be taken before cancelling.
        while not occupied.is_set():
            await asyncio.sleep(0.01)
        try:
            result = await asyncio.wait_for(
                server.handle_call_tool("cancel_build", {"build_id": "b1"}), 5
            )
        finally:
            release.set()
            await busy
        return result

    result = asyncio.run(scenario())
    assert result.structuredContent == {"cancelled": "b1"}


# --- generate_ip instance names -----------------------------------------------


def _registry_with(monkeypatch, name: str):
    from fpgazero_mcp.registry.resolver import CoreRegistry

    reg = CoreRegistry()
    manifest = {
        "name": name,
        "top_module": "uart_impl",
        "parameters": {"NAME": {"type": "string", "default": 'a"b\\c'}},
        "ports": ["clk"],
    }
    monkeypatch.setattr(reg, "get_core", lambda _n: {"manifest": manifest, "files": []})
    return reg


def test_generate_ip_default_instance_name_is_a_legal_identifier(
    monkeypatch,
) -> None:
    reg = _registry_with(monkeypatch, "uart-lite")
    out = reg.generate_ip("uart-lite")
    assert " uart_lite_inst (" in out["instantiation"]
    # A string parameter's quote and backslash are escaped.
    assert '.NAME("a\\"b\\\\c")' in out["instantiation"]


def test_generate_ip_rejects_an_illegal_instance_name(monkeypatch) -> None:
    reg = _registry_with(monkeypatch, "uart")
    out = reg.generate_ip("uart", instance_name="u-1")
    assert out["error_code"] == "invalid_input"


# --- constraint discovery from a bracketed project dir ------------------------


def test_constraint_discovery_does_not_match_a_sibling_project(scratch_dir) -> None:
    """`board[1]` as a glob matches `board1`; discovery must use it literally."""
    from fpgazero_mcp.tools.pnr import _find_constraints
    from fpgazero_mcp.tools.vivado import _find_xdc

    own = scratch_dir / "board[1]"
    sibling = scratch_dir / "board1"
    own.mkdir()
    sibling.mkdir()
    (sibling / "pins.pcf").write_text("set_io clk 35\n", encoding="utf-8")
    (sibling / "pins.xdc").write_text("# sibling\n", encoding="utf-8")
    assert _find_constraints(str(own), "ice40") is None
    assert _find_xdc(str(own)) is None
    (own / "mine.pcf").write_text("set_io clk 20\n", encoding="utf-8")
    assert _find_constraints(str(own), "ice40") == os.path.join(str(own), "mine.pcf")


# --- work_dir lock: open failures and one shared budget -----------------------


def test_work_dir_lock_open_failure_is_not_treated_as_held(
    monkeypatch, scratch_dir
) -> None:
    import fpgazero_mcp.tools.pnr as pnr

    real_open = os.open

    def deny_lock_file(path, *args, **kwargs):
        if str(path).endswith(pnr._WORK_DIR_LOCK_NAME):
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(pnr.os, "open", deny_lock_file)
    with pnr._work_dir_lock(str(scratch_dir), 1) as lock_err:
        assert lock_err and "Could not lock work_dir" in lock_err


def test_vivado_waits_for_work_dir_within_its_timeout(monkeypatch, scratch_dir) -> None:
    """Lock wait and build share one budget; Vivado builds are serialized."""
    import fpgazero_mcp.tools.pnr as pnr
    import fpgazero_mcp.tools.vivado as vv

    monkeypatch.setattr(vv.shutil, "which", lambda _cmd: "vivado")
    budgets: list[float] = []

    def fake_run(cmd, **kwargs):
        budgets.append(kwargs["timeout"])
        with open(os.path.join(os.path.dirname(cmd[-1]), "out.bit"), "wb") as f:
            f.write(b"bit")
        return subprocess.CompletedProcess(cmd, 0, stdout=ROUTED, stderr="")

    monkeypatch.setattr(vv.proctree, "run_tree", fake_run)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with pnr._work_dir_lock(str(scratch_dir), 5) as lock_err:
            assert lock_err is None
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(5)
        threading.Timer(2.0, release.set).start()
        result = pnr.place_and_route(
            code="module top; endmodule",
            top_module="top",
            target="xilinx",
            device="xc7a35tcpg236-1",
            work_dir=str(scratch_dir),
            timeout=10,
        )
    finally:
        release.set()
        t.join(10)
    assert result["success"], result
    assert budgets and budgets[0] <= 8.5  # ~2 s of the 10 s went to waiting


# --- follow-up review: build jobs, cleanup without flock, small guards --------


def test_completed_build_releases_its_job(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools import build_manager as bm

    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(scratch_dir))
    monkeypatch.setattr(bm, "_validate_build_cmd", lambda _cmd: None)
    released = threading.Event()
    monkeypatch.setattr(bm, "release", lambda _proc: released.set())
    mgr = bm.BuildManager()
    started = mgr.start([sys.executable, "-c", "pass"], work_dir=str(scratch_dir))
    assert started["success"], started
    assert released.wait(30), "the build's job was never released"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_cleanup_without_flock_keeps_a_recent_log(monkeypatch, scratch_dir) -> None:
    import errno
    import fcntl
    import time

    from fpgazero_mcp.tools import build_manager as bm

    def no_flock(_fd, _op):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_flock)
    recent = scratch_dir / "recent.log"
    old = scratch_dir / "old.log"
    recent.write_text("running\n")
    old.write_text("done\n")
    stale = time.time() - bm._UNLOCKED_IDLE_S - 60
    os.utime(old, (stale, stale))
    assert bm._unlink_unless_locked(recent) is False
    assert recent.exists()
    assert bm._unlink_unless_locked(old) is True
    assert not old.exists()


def test_glob_guard_understands_caret_negation(scratch_dir) -> None:
    from fpgazero_mcp.tools.sources import yosys_glob_conflict

    (scratch_dir / "coreb.v").write_text("module b; endmodule\n")
    listed = str(scratch_dir / "core[^a].v")
    conflict = yosys_glob_conflict([listed])
    assert conflict and "coreb.v" in conflict


def test_grouped_short_flags_with_r_choose_the_seed() -> None:
    from fpgazero_mcp.tools.pnr import has_nextpnr_seed_arg

    assert has_nextpnr_seed_arg(["-vr"])
    assert has_nextpnr_seed_arg(["-rq"])
    assert not has_nextpnr_seed_arg(["-v"])
    assert not has_nextpnr_seed_arg(["-qv"])
    assert not has_nextpnr_seed_arg(["--router", "router2"])


def test_generate_ip_rejects_a_keyword_instance_name(monkeypatch) -> None:
    reg = _registry_with(monkeypatch, "uart")
    out = reg.generate_ip("uart", instance_name="module")
    assert out["error_code"] == "invalid_input"
    assert "keyword" in out["error"]
