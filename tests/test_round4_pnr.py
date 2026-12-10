# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Regressions for place_and_route and program_fpga defects found in review."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from fpgazero_mcp.tools import pnr as pnr_mod

SRC_DIR = Path(__file__).resolve().parent.parent / "src"


@pytest.fixture
def scratch_dir(monkeypatch):
    """pytest.ini disables tmp_path (-p no:tmpdir)."""
    path = tempfile.mkdtemp(prefix="pytest_round4_")
    monkeypatch.setenv("FPGAZERO_ALLOWED_DIRS", path)
    try:
        yield Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


class _Proc:
    def __init__(self, rc: int = 0, out: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


def _netlist_from_script(cmd: list[str]) -> Path:
    script = Path(cmd[cmd.index("-s") + 1]).read_text(encoding="utf-8")
    return Path(next(t for t in script.split() if t.endswith("netlist.json")))


def _fake_tools(write_routed: bool = True, on_yosys=None, on_nextpnr=None):
    """subprocess.run stand-in for yosys + nextpnr-ice40."""

    def fake_run(cmd, **kwargs):
        if cmd[0] == "yosys":
            if on_yosys:
                on_yosys(cmd)
            _netlist_from_script(cmd).write_text("{}", encoding="utf-8")
            return _Proc()
        if on_nextpnr:
            on_nextpnr(cmd)
        if write_routed:
            Path(cmd[cmd.index("--asc") + 1]).write_text(
                ".comment fresh\n", encoding="utf-8"
            )
        return _Proc(0, "Max frequency for clock 'clk': 50.00 MHz\n")

    return fake_run


def _pnr(work_dir: Path, code: str = "module top(input clk); endmodule", **kw):
    return pnr_mod.place_and_route(
        code=code,
        top_module="top",
        target="ice40",
        device="up5k",
        package="sg48",
        work_dir=str(work_dir),
        **kw,
    )


# ---------------------------------------------------------------------------
# 1. A stale routed file in a reused work_dir is not this run's output
# ---------------------------------------------------------------------------


def test_stale_routed_output_is_not_reported(monkeypatch, scratch_dir) -> None:
    (scratch_dir / "out.asc").write_text(".comment OLD DESIGN\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _fake_tools(write_routed=False))
    result = _pnr(scratch_dir)
    assert result["success"] is False
    assert result["routed"] is False
    assert result["error_code"] == "pnr_failed"
    assert "no routed output" in result["error"]
    assert "bitstream_path" not in result
    assert not (scratch_dir / "out.asc").exists()


def test_fresh_routed_output_is_reported(monkeypatch, scratch_dir) -> None:
    (scratch_dir / "out.asc").write_text(".comment OLD DESIGN\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _fake_tools())
    result = _pnr(scratch_dir)
    assert result["success"] is True and result["routed"] is True
    assert Path(result["bitstream_path"]).read_text(encoding="utf-8") == (
        ".comment fresh\n"
    )


# ---------------------------------------------------------------------------
# 2. $readmem reached through a +define+ disables netlist reuse
# ---------------------------------------------------------------------------


def test_readmem_in_define_is_unsafe_to_cache(scratch_dir) -> None:
    src = scratch_dir / "top.v"
    src.write_text(
        "module top; reg [7:0] rom [0:1]; "
        'initial `READ_ROM("rom.hex", rom); endmodule\n',
        encoding="utf-8",
    )
    script = f"read_verilog -DREAD_ROM=$readmemh {src.as_posix()}\nsynth_ice40\n"
    _digest, issue = pnr_mod._inputs_digest(script, [str(src)], [])
    assert "$readmemh" in issue


def test_readmem_define_in_filelist_forces_resynthesis(
    monkeypatch, scratch_dir
) -> None:
    project = scratch_dir / "proj"
    project.mkdir()
    (project / "top.v").write_text(
        "module top(input clk); reg [7:0] rom [0:1]; "
        'initial `READ_ROM("rom.hex", rom); endmodule\n',
        encoding="utf-8",
    )
    (project / "rom.hex").write_text("00\n", encoding="utf-8")
    (project / "files.f").write_text(
        "+define+READ_ROM=$readmemh\ntop.v\n", encoding="utf-8"
    )
    work = scratch_dir / "work"
    calls: list[str] = []
    monkeypatch.setattr(
        subprocess, "run", _fake_tools(on_yosys=lambda c: calls.append("yosys"))
    )

    def run(**kw):
        return pnr_mod.place_and_route(
            top_module="top",
            target="ice40",
            device="up5k",
            package="sg48",
            project_dir=str(project),
            work_dir=str(work),
            **kw,
        )

    assert run()["success"]
    (project / "rom.hex").write_text("ff\n", encoding="utf-8")
    calls.clear()
    second = run(reuse_netlist=True)
    assert calls == ["yosys"], "the ROM edit must force synthesis"
    assert second["netlist_reused"] is False
    assert "$readmemh" in second["netlist_reuse_skipped"]


def test_vhdl_textio_is_unsafe_to_cache(scratch_dir) -> None:
    src = scratch_dir / "rom.vhd"
    src.write_text(
        "library std; use std.textio.all;\nentity rom is end;\n", encoding="utf-8"
    )
    _digest, issue = pnr_mod._inputs_digest("ghdl rom\n", [str(src)], [])
    assert "textio" in issue


# ---------------------------------------------------------------------------
# 3. Moving a header to an earlier include dir changes the fingerprint
# ---------------------------------------------------------------------------


def test_moving_header_between_include_dirs_changes_digest(scratch_dir) -> None:
    a, b, c = (scratch_dir / n for n in ("a", "b", "c"))
    for d in (a, b, c):
        d.mkdir()
    top = scratch_dir / "src" / "top.v"
    top.parent.mkdir()
    top.write_text('`include "opts.vh"\nmodule top; endmodule\n', encoding="utf-8")
    (a / "opts.vh").write_text("`define W 1\n", encoding="utf-8")
    (b / "opts.vh").write_text("`define W 2\n", encoding="utf-8")
    inc = [str(c), str(a), str(b)]

    def digest() -> str:
        srcs = [str(top), *pnr_mod._header_files(inc, [str(top)])]
        return pnr_mod._inputs_digest("synth\n", srcs, inc)[0]

    before = digest()
    # Now c/opts.vh ("W 2") is found before a/opts.vh ("W 1").
    os.replace(b / "opts.vh", c / "opts.vh")
    assert digest() != before


def test_include_dir_order_is_part_of_digest(scratch_dir) -> None:
    top = scratch_dir / "top.v"
    top.write_text("module top; endmodule\n", encoding="utf-8")
    d1, d2 = str(scratch_dir / "x"), str(scratch_dir / "y")
    one = pnr_mod._inputs_digest("s", [str(top)], [d1, d2])[0]
    two = pnr_mod._inputs_digest("s", [str(top)], [d2, d1])[0]
    assert one != two


# ---------------------------------------------------------------------------
# 4. Builds sharing a work_dir are serialized
# ---------------------------------------------------------------------------


def test_concurrent_builds_in_one_work_dir_do_not_interleave(
    monkeypatch, scratch_dir
) -> None:
    events: list[tuple[str, str]] = []
    lock = threading.Lock()

    def on_yosys(cmd):
        with lock:
            events.append(("synth", threading.current_thread().name))
        time.sleep(0.3)

    def on_nextpnr(cmd):
        with lock:
            events.append(("routed", threading.current_thread().name))

    monkeypatch.setattr(
        subprocess, "run", _fake_tools(on_yosys=on_yosys, on_nextpnr=on_nextpnr)
    )
    results: dict[str, dict] = {}
    designs = {
        "A": "module top(input clk); endmodule",
        "B": "module top(input clk, input rst); endmodule",
    }

    def build(name: str) -> None:
        results[name] = _pnr(scratch_dir, designs[name])

    threads = [threading.Thread(target=build, args=(n,), name=n) for n in designs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(r["success"] for r in results.values()), results
    # Each build runs synthesis -> place and route without the other between.
    first = events[0][1]
    assert [who for _, who in events[:2]] == [first, first], events


def test_work_dir_held_by_another_process_reports_busy(
    monkeypatch, scratch_dir
) -> None:
    holder = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "from fpgazero_mcp.tools.pnr import _work_dir_lock\n"
        "with _work_dir_lock(sys.argv[1], 10) as lock_err:\n"
        "    print('busy' if lock_err else 'locked', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", holder, str(scratch_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline().strip() == "locked"
        ran: list[str] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            _fake_tools(on_yosys=lambda c: ran.append("yosys")),
        )
        result = _pnr(scratch_dir, timeout=1)
        assert result["success"] is False
        assert result["error_code"] == "timeout"
        assert "in use" in result["error"]
        assert ran == []
    finally:
        if child.stdin:
            child.stdin.close()
        child.wait(timeout=10)
    # Released when the holder exits: the next build proceeds.
    monkeypatch.setattr(subprocess, "run", _fake_tools())
    assert _pnr(scratch_dir, timeout=5)["success"] is True


# ---------------------------------------------------------------------------
# 5. -r/--randomize-seed conflicts with a wrapper-supplied seed
# ---------------------------------------------------------------------------


def _no_tools(*_a, **_k):
    raise AssertionError("no tool should run for invalid input")


@pytest.mark.parametrize("flag", ["-r", "--randomize-seed"])
def test_randomize_seed_rejected_with_seed(monkeypatch, scratch_dir, flag) -> None:
    monkeypatch.setattr(subprocess, "run", _no_tools)
    result = _pnr(scratch_dir, seed=7, nextpnr_args=[flag])
    assert result["error_code"] == "invalid_input"
    assert "randomize-seed" in result["error"]


@pytest.mark.parametrize("flag", ["-r", "--randomize-seed"])
def test_randomize_seed_rejected_in_sweep(monkeypatch, flag) -> None:
    from fpgazero_mcp.tools.timing import close_timing

    monkeypatch.setattr(subprocess, "run", _no_tools)
    result = close_timing(
        code="module top(input clk); endmodule",
        top_module="top",
        target="ice40",
        device="up5k",
        package="sg48",
        nextpnr_args=[flag],
    )
    assert result["error_code"] == "invalid_input"


def test_randomize_seed_allowed_without_seed(monkeypatch, scratch_dir) -> None:
    captured: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_tools(on_nextpnr=lambda c: captured.append(list(c))),
    )
    assert _pnr(scratch_dir, nextpnr_args=["-r"])["success"] is True
    assert "-r" in captured[0]


# ---------------------------------------------------------------------------
# 6. program_fpga sniffs file contents, not just the suffix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "name", "content"),
    [
        ("ice40", "firmware.bin", b".comment from next-pnr\n.device 1k\n"),
        ("ecp5", "top.bit", b".device LFE5U-25F\n.comment x\n"),
        ("nexus", "top.bin", b"X1Y1.A.B\nX2Y2.C.D\n"),
        ("gowin", "top.fs", b'{"creator": "nextpnr"}'),
    ],
)
def test_routed_text_under_bitstream_name_is_refused(
    monkeypatch, scratch_dir, target, name, content
) -> None:
    from fpgazero_mcp.tools.program import program_fpga

    path = scratch_dir / name
    path.write_bytes(content)
    monkeypatch.setattr(subprocess, "run", _no_tools)
    result = program_fpga(target=target, bitstream_path=str(path))
    assert result["error_code"] == "invalid_input"
    assert "Pack" in result["error"]


def test_packed_binary_file_is_programmed(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools.program import program_fpga

    path = scratch_dir / "firmware.bin"
    path.write_bytes(b"\xff\x00\x00\xff\x7e\xaa\x99\x7e" + bytes(range(256)))
    ran: list[list[str]] = []

    def fake_run(cmd, **_k):
        ran.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = program_fpga(target="ice40", bitstream_path=str(path))
    assert result["success"] is True
    assert ran == [["iceprog", str(path)]]


def test_empty_bitstream_file_is_refused(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools.program import program_fpga

    path = scratch_dir / "empty.bin"
    path.write_bytes(b"")
    monkeypatch.setattr(subprocess, "run", _no_tools)
    result = program_fpga(target="ice40", bitstream_path=str(path))
    assert result["error_code"] == "invalid_input"


def test_ecp5_svf_file_is_programmed(monkeypatch, scratch_dir) -> None:
    """ecppack --svf output is text by design; openFPGALoader programs it."""
    import subprocess as sp

    from fpgazero_mcp.tools import program

    svf = scratch_dir / "top.svf"
    svf.write_text(
        "! Generated by ecppack\nHDR 0;\nSIR 8 TDI (E0);\n", encoding="utf-8"
    )
    calls: list = []
    monkeypatch.setattr(
        program.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or sp.CompletedProcess(cmd, 0, "", ""),
    )
    r = program.program_fpga(target="ecp5", bitstream_path=str(svf))
    assert r["success"], r
    assert calls and str(svf) in calls[0]
