# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Regression tests for the round-4 review fixes in formal.py and sources.py."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

_SBY_PASS = "SBY 13:37:02 [design] DONE (PASS, rc=0)\n"
_SBY_FAIL_LIVE = """\
SBY 13:37:02 [design] summary: engine_0 (aiger suprove) returned FAIL
SBY 13:37:02 [design] DONE (FAIL, rc=2)
"""


@pytest.fixture
def scratch_dir(monkeypatch):
    """pytest.ini disables tmp_path (-p no:tmpdir)."""
    path = Path(tempfile.mkdtemp(prefix="pytest_round4_fs_"))
    monkeypatch.setenv("FPGAZERO_ALLOWED_DIRS", str(path))
    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(path / "data"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _fake_sby(monkeypatch, stdout: str, captured: dict, during=None):
    """Replace sby: record design.sby, optionally run `during(cwd)` mid-run."""
    from fpgazero_mcp.tools import proctree

    def fake_run(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        captured["sby"] = (cwd / "design.sby").read_text(encoding="utf-8")
        captured["cwd"] = cwd
        if during is not None:
            during(cwd)
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(proctree, "run_tree", fake_run)


def _read_lines(sby: str) -> dict[str, list[str]]:
    """Map each `read` line's source name to its -I directories, in order."""
    out: dict[str, list[str]] = {}
    for line in sby.splitlines():
        if line.startswith("read "):
            words = line.split()
            out[words[-1]] = [w[2:] for w in words if w.startswith("-I")]
    return out


def _yowasp_yosys() -> str | None:
    return shutil.which("yowasp-yosys")


# --- 1. per-source include precedence -----------------------------------------


class TestFormalIncludePrecedence:
    def test_each_source_searches_its_own_directory_first(
        self, monkeypatch, scratch_dir
    ) -> None:
        """A shared +incdir+ must not shadow the header beside a source."""
        from fpgazero_mcp.tools.formal import formal_verify

        proj = scratch_dir / "proj"
        for sub, val in (("a", "1"), ("b", "2"), ("fallback", "0")):
            (proj / sub).mkdir(parents=True)
            (proj / sub / "cfg.vh").write_text(f"`define V {val}\n", encoding="utf-8")
        (proj / "a" / "ma.v").write_text(
            '`include "cfg.vh"\nmodule ma; endmodule\n', encoding="utf-8"
        )
        (proj / "b" / "mb.v").write_text(
            '`include "cfg.vh"\nmodule top; ma u(); endmodule\n', encoding="utf-8"
        )
        (proj / "files.f").write_text(
            "+incdir+fallback\na/ma.v\nb/mb.v\n", encoding="utf-8"
        )
        cap: dict = {}
        _fake_sby(monkeypatch, _SBY_PASS, cap)
        r = formal_verify(project_dir=str(proj), top_module="top")
        assert r["status"] == "PASS", r
        dirs = _read_lines(cap["sby"])

        # Compare resolved paths: the temp dir is reached through a symlink
        # on macOS (/var -> /private/var) and an 8.3 short name on Windows CI.
        def real(p) -> str:
            return os.path.normcase(os.path.realpath(p))

        assert real(dirs["ma.v"][0]) == real(proj / "a")
        assert real(dirs["mb.v"][0]) == real(proj / "b")
        fallback = real(proj / "fallback")
        for name in ("ma.v", "mb.v"):
            assert fallback in {real(d) for d in dirs[name][1:]}

    def test_sby_script_orders_own_dirs_before_shared(self) -> None:
        from fpgazero_mcp.tools.formal import _sby_script

        script = _sby_script(
            ["/p/a/x.v", "/p/b/y.v"],
            "verilog",
            "top",
            ["/shared", "/p/b"],
            [],
            [["/p/a"], ["/p/b"]],
        )
        lines = [ln for ln in script.splitlines() if ln.startswith("read ")]
        assert lines[0] == "read -formal -I/p/a -I/shared -I/p/b x.v"
        # Duplicates collapse, keeping the source's own directory first.
        assert lines[1] == "read -formal -I/p/b -I/shared y.v"

    @pytest.mark.skipif(_yowasp_yosys() is None, reason="yowasp-yosys not installed")
    def test_generated_order_picks_the_local_header_in_real_yosys(
        self, scratch_dir
    ) -> None:
        """Run the generated read line through Yosys: the local header wins.

        YoWASP can't open absolute Windows paths, so the directories are
        relative to Yosys's working directory, as staged sources are in sby.
        """
        from fpgazero_mcp.tools.formal import _sby_script

        (scratch_dir / "local").mkdir()
        (scratch_dir / "fallback").mkdir()
        (scratch_dir / "local" / "cfg.vh").write_text("`define V 1\n", encoding="utf-8")
        (scratch_dir / "fallback" / "cfg.vh").write_text(
            "`define V 0\n", encoding="utf-8"
        )
        (scratch_dir / "top.v").write_text(
            '`include "cfg.vh"\nmodule top(output o); assign o = `V; endmodule\n',
            encoding="utf-8",
        )
        script = _sby_script(["top.v"], "verilog", "top", ["fallback"], [], [["local"]])
        (scratch_dir / "t.ys").write_text(
            script + "write_verilog -noattr out.v\n", encoding="utf-8"
        )
        proc = subprocess.run(
            [_yowasp_yosys() or "", "-q", "-s", "t.ys"],
            cwd=scratch_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        out = (scratch_dir / "out.v").read_text(encoding="utf-8")
        assert "assign o = 1'h1;" in out


# --- 2. include directories with whitespace -----------------------------------


class TestFormalIncludeDirsWithSpaces:
    def test_dirs_with_spaces_are_linked_not_skipped(
        self, monkeypatch, scratch_dir
    ) -> None:
        from fpgazero_mcp.tools.formal import formal_verify

        proj = scratch_dir / "my proj"
        (proj / "inc dir").mkdir(parents=True)
        (proj / "inc dir" / "defs.vh").write_text("`define W 8\n", encoding="utf-8")
        (proj / "local.vh").write_text("`define X 1\n", encoding="utf-8")
        (proj / "top.v").write_text(
            '`include "defs.vh"\n`include "local.vh"\nmodule top; endmodule\n',
            encoding="utf-8",
        )
        seen: dict = {}

        def during(cwd: Path) -> None:
            # Resolve every -I the way sby's Yosys would, from design/src.
            src = cwd / "design" / "src"
            src.mkdir(parents=True)
            line = next(
                x
                for x in (cwd / "design.sby").read_text().splitlines()
                if x.startswith("read ")
            )
            words = line.split()
            assert all(not any(c.isspace() for c in w) for w in words)
            dirs = [w[2:] for w in words if w.startswith("-I")]
            seen["found"] = {
                h: any((src / d / h).is_file() for d in dirs)
                for h in ("defs.vh", "local.vh")
            }

        cap: dict = {}
        _fake_sby(monkeypatch, _SBY_PASS, cap, during)
        r = formal_verify(project_dir=str(proj), include_dirs=["inc dir"])
        assert r["status"] == "PASS", r
        assert "warnings" not in r
        assert seen["found"] == {"defs.vh": True, "local.vh": True}
        # The links are gone and their targets untouched.
        assert not any(p.name.startswith("_fz_inc") for p in cap["cwd"].glob("*"))
        assert (proj / "inc dir" / "defs.vh").is_file()
        assert (proj / "local.vh").is_file()

    def test_unlinkable_dir_is_an_error(self, monkeypatch, scratch_dir) -> None:
        """Dropping a directory from the search order could let a
        lower-priority header win, so sby must not run at all."""
        from fpgazero_mcp.tools import formal

        monkeypatch.setattr(formal, "_alias_dir", lambda *a: None)
        proj = scratch_dir / "proj"
        (proj / "inc dir").mkdir(parents=True)
        (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        cap: dict = {}
        _fake_sby(monkeypatch, _SBY_PASS, cap)
        r = formal.formal_verify(project_dir=str(proj), include_dirs=["inc dir"])
        assert r["error_code"] == "invalid_input", r
        assert "inc dir" in r["error"]
        assert "sby" not in cap


def test_listed_header_does_not_shadow_a_sources_own_header(
    monkeypatch, scratch_dir
) -> None:
    """A header listed in files.f must not be staged next to the sources,
    where Yosys would find it before any -I directory."""
    from fpgazero_mcp.tools.formal import formal_verify

    proj = scratch_dir / "proj"
    for d in ("rtl", "fallback"):
        (proj / d).mkdir(parents=True)
    (proj / "rtl" / "cfg.vh").write_text("`define LIMIT 3\n", encoding="utf-8")
    (proj / "fallback" / "cfg.vh").write_text("`define LIMIT 15\n", encoding="utf-8")
    (proj / "rtl" / "top.v").write_text(
        '`include "cfg.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    (proj / "files.f").write_text("fallback/cfg.vh\nrtl/top.v\n", encoding="utf-8")
    cap: dict = {}
    _fake_sby(monkeypatch, _SBY_PASS, cap)
    r = formal_verify(project_dir=str(proj), top_module="top")
    assert r["status"] == "PASS", r
    files = cap["sby"].split("[files]")[1].split()
    # Staged (and compiled) from a subdirectory, never flat next to top.v.
    assert "cfg.vh" not in files
    assert "_fz_hdr0/cfg.vh" in files

    def real(p) -> str:
        return os.path.normcase(os.path.realpath(p))

    order = [real(d) for d in _read_lines(cap["sby"])["top.v"]]
    assert order.index(real(proj / "rtl")) < order.index(real(proj / "fallback"))


# --- 3. live-mode witnesses ---------------------------------------------------


def test_live_mode_aiw_witness_is_kept(monkeypatch, scratch_dir) -> None:
    from fpgazero_mcp.tools.formal import formal_verify

    def during(cwd: Path) -> None:
        witness = cwd / "design" / "engine_0" / "trace.aiw"
        witness.parent.mkdir(parents=True)
        witness.write_text("1\nb0\n", encoding="utf-8")

    _fake_sby(monkeypatch, _SBY_FAIL_LIVE, {}, during)
    r = formal_verify(
        code="module top(input clk); endmodule\n", mode="live", engine="aiger-suprove"
    )
    assert r["status"] == "FAIL"
    kept = [Path(t) for t in r.get("traces", [])]
    assert any(t.suffix == ".aiw" and t.is_file() for t in kept), r


def test_passing_run_does_not_publish_its_aiw(monkeypatch, scratch_dir) -> None:
    """sby creates trace.aiw before the verdict; on PASS it is no witness."""
    from fpgazero_mcp.tools.formal import formal_verify

    def during(cwd: Path) -> None:
        witness = cwd / "design" / "engine_0" / "trace.aiw"
        witness.parent.mkdir(parents=True)
        witness.write_text("0\n", encoding="utf-8")

    monkeypatch.setenv("FPGAZERO_DATA_DIR", str(scratch_dir))
    _fake_sby(monkeypatch, _SBY_PASS, {}, during)
    r = formal_verify(
        code="module top(input clk); endmodule\n", mode="live", engine="aiger-suprove"
    )
    assert r["status"] == "PASS", r
    assert not r.get("traces"), r


# --- 4. project directories with wildcard characters --------------------------


def test_project_dir_with_brackets_does_not_match_siblings(scratch_dir) -> None:
    from fpgazero_mcp.tools.sources import resolve_source_inputs

    proj = scratch_dir / "board[1]"
    proj.mkdir()
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    sibling = scratch_dir / "board1"
    sibling.mkdir()
    (sibling / "other.v").write_text("module other; endmodule\n", encoding="utf-8")
    sources, error = resolve_source_inputs(project_dir=str(proj), tmpdir="")
    assert error is None
    assert [Path(p).name for p in sources.paths] == ["top.v"]


def test_project_path_that_yosys_would_expand_is_rejected(scratch_dir) -> None:
    """Yosys globs file names: board[1]/top.v would read board1/top.v."""
    from fpgazero_mcp.tools.sources import resolve_source_inputs

    for name in ("board[1]", "board1"):
        (scratch_dir / name).mkdir()
        (scratch_dir / name / "top.v").write_text(
            f"// {name}\nmodule top; endmodule\n", encoding="utf-8"
        )
    _, error = resolve_source_inputs(
        project_dir=str(scratch_dir / "board[1]"), tmpdir=""
    )
    assert error is not None and "wildcard" in error
    assert "board1" in error


# --- 5. multi-value filelist directives ---------------------------------------


def test_filelist_plusargs_take_several_values(scratch_dir) -> None:
    from fpgazero_mcp.tools.sources import parse_filelist

    for d in ("board", "common"):
        (scratch_dir / d).mkdir()
    fl = scratch_dir / "files.f"
    fl.write_text("+incdir+board+common\n+define+A+B=1\ntop.v\n", encoding="utf-8")
    _, incdirs, defines = parse_filelist(str(fl), str(scratch_dir))
    assert [Path(d) for d in incdirs] == [
        (scratch_dir / "board").resolve(),
        (scratch_dir / "common").resolve(),
    ]
    assert defines == ["A", "B=1"]


# --- 6. file names with brackets ----------------------------------------------


class TestBracketFileNames:
    def test_validate_filename_allows_brackets(self) -> None:
        from fpgazero_mcp.tools.sources import validate_filename

        assert validate_filename("core[0].sv") is None

    def test_lint_project_accepts_bracket_names(self, monkeypatch) -> None:
        from fpgazero_mcp.tools import lint

        cap: dict = {}

        def fake_run(cmd, **kwargs):
            cap["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(lint.subprocess, "run", fake_run)
        r = lint.lint_project(
            {"core[0].sv": "module core0; endmodule\n"}, language="systemverilog"
        )
        assert r["success"] is True, r
        assert any(Path(a).name == "core[0].sv" for a in cap["cmd"])

    def test_bracket_name_reaches_the_yosys_script(self, scratch_dir) -> None:
        from fpgazero_mcp.tools.sources import resolve_source_inputs, yosys_read_cmds

        sources, error = resolve_source_inputs(
            files={"core[0].sv": "module core0; endmodule\n"},
            language="systemverilog",
            tmpdir=str(scratch_dir),
        )
        assert error is None
        script = yosys_read_cmds(sources.paths, "systemverilog", "core0")
        assert script.strip().endswith("core[0].sv")

    def test_names_yosys_would_expand_to_each_other_are_rejected(
        self, scratch_dir
    ) -> None:
        from fpgazero_mcp.tools.sources import resolve_source_inputs

        _, error = resolve_source_inputs(
            files={
                "core[0].v": "module a; endmodule\n",
                "core0.v": "module b; endmodule\n",
            },
            tmpdir=str(scratch_dir),
        )
        assert error is not None and "wildcard" in error

    def test_formal_rejects_names_that_clash_once_flattened(
        self, monkeypatch, scratch_dir
    ) -> None:
        from fpgazero_mcp.tools.formal import formal_verify

        proj = scratch_dir / "proj"
        (proj / "a").mkdir(parents=True)
        (proj / "b").mkdir()
        (proj / "a" / "core[0].v").write_text(
            "module c0; endmodule\n", encoding="utf-8"
        )
        (proj / "b" / "core0.v").write_text("module top; endmodule\n", encoding="utf-8")
        _fake_sby(monkeypatch, _SBY_PASS, {})
        r = formal_verify(project_dir=str(proj))
        assert r["error_code"] == "invalid_input"
        assert "core0.v" in r["error"]

    def test_formal_rejects_names_sby_cannot_stage(
        self, monkeypatch, scratch_dir
    ) -> None:
        from fpgazero_mcp.tools.formal import formal_verify

        _fake_sby(monkeypatch, _SBY_PASS, {})
        r = formal_verify(files={"my top.v": "module top; endmodule\n"})
        assert r["error_code"] == "invalid_input"
        assert "whitespace" in r["error"]

    def test_yosys_read_cmds_quotes_paths_with_spaces(self) -> None:
        from fpgazero_mcp.tools.sources import yosys_read_cmds

        script = yosys_read_cmds(["/w/my dir/top.v"], "verilog")
        assert script == 'read_verilog "/w/my dir/top.v"\n'

    @pytest.mark.skipif(_yowasp_yosys() is None, reason="yowasp-yosys not installed")
    def test_real_yosys_reads_bracket_and_quoted_names(self, scratch_dir) -> None:
        from fpgazero_mcp.tools.sources import yosys_read_cmds

        (scratch_dir / "core[0].v").write_text(
            "module c0(output o); assign o = 1; endmodule\n", encoding="utf-8"
        )
        (scratch_dir / "my top.v").write_text(
            "module top(output o); c0 u(.o(o)); endmodule\n", encoding="utf-8"
        )
        script = yosys_read_cmds(["core[0].v", "my top.v"], "verilog")
        (scratch_dir / "t.ys").write_text(
            script + "hierarchy -top top\n", encoding="utf-8"
        )
        proc = subprocess.run(
            [_yowasp_yosys() or "", "-s", "t.ys"],
            cwd=scratch_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ERROR" not in proc.stdout
