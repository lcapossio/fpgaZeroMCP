# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""First-class Vivado place-and-route backend.

Generates a non-project batch TCL script (read sources -> synth_design ->
opt/place/route -> reports -> write_bitstream), runs ``vivado -mode batch``,
and parses the log into the same structured shape as the nextpnr backend.
No hand-written TCL required.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
from typing import Callable
from uuid import uuid4

from fpgazero_mcp.tools import proctree
from fpgazero_mcp.tools.build_parser import parse_build_log
from fpgazero_mcp.tools.progress import make_reporter
from fpgazero_mcp.tools.sources import (
    resolve_source_inputs,
    validate_path_in_roots,
    validate_top_module,
)
from fpgazero_mcp.tools.textutil import truncate_log
from fpgazero_mcp.paths import data_root
from fpgazero_mcp.tools.workspace import temporary_workspace

# Xilinx part numbers: letters, digits, dash (e.g. xc7a35ticsg324-1L)
_PART_RE = re.compile(r"^[A-Za-z0-9\-]+$")

# Directives are interpolated into the generated TCL, so they are restricted to
# a known-good set rather than accepting arbitrary text. These are the ones that
# matter for timing closure; Vivado accepts more.
SYNTH_DIRECTIVES = (
    "default",
    "PerformanceOptimized",
    "AreaOptimized_high",
    "AlternateRoutability",
    "RuntimeOptimized",
)
PLACE_DIRECTIVES = (
    "default",
    "Explore",
    "ExtraTimingOpt",
    "ExtraPostPlacementOpt",
    "WLDrivenBlockPlacement",
    "RuntimeOptimized",
)
ROUTE_DIRECTIVES = (
    "default",
    "Explore",
    "AggressiveExplore",
    "NoTimingRelaxation",
    "MoreGlobalIterations",
    "HigherDelayCost",
    "RuntimeOptimized",
)

# A number that can't swallow a sentence-ending period: Vivado prints
# "Post Placement Timing Summary WNS=6.361. For the most ...", and a
# [\d.]+ capture there makes float() raise.
_NUM = r"-?(?:\d+(?:\.\d*)?|\.\d+)"

_RE_XDC_CLOCK = re.compile(r"\bcreate_(?:generated_)?clock\b")
_RE_XDC_PERIOD = re.compile(
    rf"\bcreate_clock[ \t]+[^;\n]*?-period[ \t]+({_NUM})(?=\s|$)"
)

# route_design inline summary: "Estimated Timing Summary | WNS=0.087 | TNS=0.000"
# Several appear per run (placement estimates, then routing); the last wins.
_RE_WNS_INLINE = re.compile(r"\bWNS\s*=\s*(" + _NUM + ")")
_RE_TNS_INLINE = re.compile(r"\bTNS\s*=\s*(" + _NUM + ")")

# Printed by Vivado once routing finishes, before any later step can fail.
_RE_ROUTE_DONE = re.compile(r"^route_design completed successfully", re.M)

# report_timing_summary table:
#     WNS(ns)      TNS(ns)  TNS Failing Endpoints ... WHS(ns)      THS(ns) ...
#     -------      -------  --------------------- ... -------      ------- ...
#       0.123        0.000                      0 ...   0.045        0.000 ...
_RE_TIMING_TABLE = re.compile(
    r"WNS\(ns\)\s+TNS\(ns\).*?\n[\s-]+\n\s*"
    r"(-?[\d.]+)\s+(-?[\d.]+)\s+\d+\s+\d+\s+(-?[\d.]+)\s+(-?[\d.]+)",
    re.S,
)


_TCL_BARE_WORD = re.compile(r"[A-Za-z0-9_.:/+-]+")
_TCL_ESCAPE = frozenset(' \t"$[]{}\\;')


def _tcl_word(s: str) -> str:
    """Quote s as one literal Tcl word: no variable, command or backslash
    substitution, no word or command splitting.

    Brace quoting is literal but cannot hold an unbalanced brace: a source
    file named 'a}; exec ...; #.v' would close the quote and run the rest
    as Tcl. Such strings are backslash-escaped character by character
    instead. Control characters are refused outright (backslash-newline is
    a line continuation in Tcl, so it cannot be escaped that way).
    """
    if any(ord(c) < 0x20 or c == "\x7f" for c in s):
        raise ValueError(f"control character in Tcl argument: {s!r}")
    if _TCL_BARE_WORD.fullmatch(s):
        return s
    if not any(c in s for c in "{}\\"):
        return "{" + s + "}"
    return "".join("\\" + c if c in _TCL_ESCAPE else c for c in s)


def _tcl_path(path: str) -> str:
    """Format a filesystem path for Tcl: forward slashes, quoted literally
    (brace-quoted whenever braces can hold it)."""
    p = path.replace("\\", "/")
    word = _tcl_word(p)
    return "{" + p + "}" if word == p else word


def _generate_tcl(
    src_paths: list[str],
    language: str,
    top_module: str,
    part: str,
    xdc_file: str | None,
    bit_file: str,
    synth_directive: str = "default",
    place_directive: str = "default",
    route_directive: str = "default",
    phys_opt: bool = False,
    *,
    include_dirs: list[str] | None = None,
    defines: list[str] | None = None,
) -> str:
    """Build the non-project batch flow script.

    The *_directive arguments steer Vivado effort/strategy; "default" omits the
    flag entirely, so an unsteered call emits exactly the original script.
    phys_opt inserts a physical-optimization pass after placement, the usual
    next lever once placement alone will not close timing.
    """
    lines: list[str] = []
    if language == "vhdl":
        for p in src_paths:
            lines.append(f"read_vhdl -vhdl2008 {_tcl_path(p)}")
    else:
        flag = "-sv " if language == "systemverilog" else ""
        for p in src_paths:
            lines.append(f"read_verilog {flag}{_tcl_path(p)}")
    if xdc_file:
        lines.append(f"read_xdc {_tcl_path(xdc_file)}")

    def _flag(directive: str) -> str:
        return "" if directive == "default" else f" -directive {directive}"

    # top_module may legally contain '$' (Verilog identifier), which Tcl
    # would substitute; part and directives are allowlist-checked.
    synth_args = [
        f"synth_design -top {_tcl_word(top_module)} -part {part}"
        f"{_flag(synth_directive)}"
    ]
    if language != "vhdl":
        if include_dirs:
            paths = " ".join(_tcl_path(directory) for directory in include_dirs)
            synth_args.append(f"-include_dirs [list {paths}]")
        synth_args.extend(
            f"-verilog_define {_tcl_word(define)}" for define in defines or []
        )
    lines.append(" ".join(synth_args))
    lines.append("opt_design")
    lines.append(f"place_design{_flag(place_directive)}")
    if phys_opt:
        lines.append("phys_opt_design")
    lines.append(f"route_design{_flag(route_directive)}")
    lines += [
        "report_utilization",
        "report_timing_summary -no_detailed_paths",
        f"write_bitstream -force {_tcl_path(bit_file)}",
    ]
    return "\n".join(lines) + "\n"


def _strip_xdc_comments(xdc: str) -> str:
    """Drop XDC (Tcl) comments: whole-line `#` and trailing `;# ...`."""
    kept: list[str] = []
    for line in xdc.splitlines():
        if line.lstrip().startswith("#"):
            continue
        # Tcl only starts a comment where a command could start, so a
        # trailing comment needs a preceding ';'. A '#' inside a command
        # (e.g. a bus index in get_ports {d[#]}) is not a comment.
        cut = re.search(r";\s*#", line)
        kept.append(line[: cut.start()] if cut else line)
    return "\n".join(kept)


def _xdc_clock_period(xdc: str) -> float | None:
    """Return the period of a single literal clock constraint, when available.

    Only a fallback: the clock tables in Vivado's own timing summary (see
    _parse_clock_tables) describe the clocks actually implemented and are
    preferred whenever the log has them.
    """
    active = _strip_xdc_comments(xdc)
    # A global timing summary cannot be converted to a frequency when its
    # worst slack could come from a clock with a different period.
    if len(_RE_XDC_CLOCK.findall(active)) != 1:
        return None
    match = _RE_XDC_PERIOD.search(active)
    if match:
        period = float(match[1])
        if period > 0:
            return period
    return None


_RE_TABLE_TOKEN = re.compile(r"\{[^}]*\}|\S+")


def _report_table(log: str, title: str) -> list[dict[str, str]]:
    """Rows of the last `| <title>` table of report_timing_summary.

    Vivado aligns cells under a dashed rule, left-aligned in the Clock
    Summary and right-aligned in the slack tables, and leaves a cell blank
    when it has no value (a clock with no setup paths has no WNS). So each
    token goes to the dashed column it overlaps, not to its ordinal position.
    """
    start = log.rfind("| " + title)
    if start < 0:
        return []
    # The table runs to its section boundary however many clocks it lists;
    # only the header is expected within the first few lines.
    lines = log[start:].splitlines()[1:]
    for i, line in enumerate(lines[: min(12, len(lines) - 1)]):
        # The header is the first text line directly above a dashed rule
        # ("Clock ...", "From Clock ...", "Path Group ..."); the title's own
        # underline and the section rules start with '|' or '-'.
        if (
            line.strip()
            and not line.lstrip().startswith(("|", "-"))
            and lines[i + 1].lstrip().startswith("-----")
        ):
            header, rule, body = line, lines[i + 1], lines[i + 2 :]
            break
    else:
        return []
    spans = [(m.start(), m.end()) for m in re.finditer(r"-+", rule)]
    names: list[str] = []
    for s, e in spans:
        names.append(header[s : max(e, s + 1)].strip() or f"col{len(names)}")
    rows: list[dict[str, str]] = []
    for line in body:
        if not line.strip():
            if rows:
                break
            continue
        if line.startswith(("---", "| ")):
            break
        row: dict[str, str] = {}
        for tok in _RE_TABLE_TOKEN.finditer(line):
            ts, te = tok.span()
            overlap = [max(0, min(te, e) - max(ts, s)) for s, e in spans]
            best = max(range(len(spans)), key=lambda k: overlap[k])
            if overlap[best] == 0:
                # In a gap between rules: take the nearest column.
                best = min(
                    range(len(spans)),
                    key=lambda k: min(abs(ts - spans[k][1]), abs(spans[k][0] - te)),
                )
            row[names[best]] = (row.get(names[best], "") + " " + tok.group()).strip()
        rows.append(row)
    return rows


def _float_or_none(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _parse_clock_tables(log: str) -> dict[str, dict]:
    """Per-clock period and slack from the timing summary's clock tables."""
    clocks: dict[str, dict] = {}
    for row in _report_table(log, "Clock Summary"):
        name = row.get("Clock")
        period = _float_or_none(row.get("Period(ns)"))
        if name and period:
            clocks[name] = {"period_ns": period}
    for row in _report_table(log, "Intra Clock Table"):
        name = row.get("Clock")
        if not name or name not in clocks:
            continue
        clk = clocks[name]
        wns = _float_or_none(row.get("WNS(ns)"))
        whs = _float_or_none(row.get("WHS(ns)"))
        if wns is not None:
            clk["wns_ns"] = wns
            if clk["period_ns"] > wns:
                clk["max_freq_mhz"] = round(1000.0 / (clk["period_ns"] - wns), 2)
        if whs is not None:
            clk["whs_ns"] = whs
    return clocks


def _exact_fmax(clock: dict) -> float | None:
    """A clock's fmax before rounding, so a target is compared exactly."""
    period, wns = clock.get("period_ns"), clock.get("wns_ns")
    if period and wns is not None and period > wns:
        return 1000.0 / (period - wns)
    return clock.get("max_freq_mhz")


def _failing_cross_paths(log: str) -> list[str]:
    """Inter-clock and other path groups with negative setup slack.

    Per-clock fmax only covers paths within one clock. Paths between clocks
    and other path groups (e.g. set_max_delay groups) have fixed
    requirements that do not scale with a clock, so any failure there makes
    a per-clock verdict untrustworthy.
    """
    failing: list[str] = []
    for title in ("Inter Clock Table", "Other Path Groups Table"):
        for row in _report_table(log, title):
            wns = _float_or_none(row.get("WNS(ns)"))
            if wns is not None and wns < 0:
                label = " -> ".join(
                    v
                    for v in (
                        row.get("Path Group"),
                        row.get("From Clock"),
                        row.get("To Clock"),
                    )
                    if v
                )
                failing.append(f"{label} ({wns} ns)")
    return failing


def evaluate_target(timing: dict, target_mhz: float) -> None:
    """Set timing["meets_target"]: True, False, or None when unknowable.

    One timed clock: compare its fmax with the target. Several timed clocks:
    the target names no clock, so it is met when every clock reaches it,
    missed when none does, and unknown otherwise. A hold violation fails
    at any frequency.
    """
    timing["target_mhz"] = target_mhz
    if (timing.get("whs_ns") or 0) < 0:
        timing["meets_target"] = False
        return
    clocks = timing.get("clocks") or {}
    fmax = timing.get("max_freq_mhz")
    timed = [c for c in clocks.values() if c.get("max_freq_mhz") is not None]
    per_clock = [f for f in (_exact_fmax(c) for c in timed) if f is not None]
    if fmax is not None:
        # Compare unrounded: 49.9975 MHz rounds to 50.0 but misses 50 MHz.
        if len(timed) == 1:
            fmax = _exact_fmax(timed[0])
        elif not clocks:
            fmax = _exact_fmax(timing)
    verdict: bool | None
    note = ""
    if fmax is not None:
        verdict = fmax >= target_mhz
    elif per_clock and all(f >= target_mhz for f in per_clock):
        verdict = True
    elif per_clock and not any(f >= target_mhz for f in per_clock):
        verdict = False
    else:
        verdict = None
        note = (
            f"target_mhz is ambiguous for {len(per_clock)} timed clocks; "
            "see timing.clocks for each clock's fmax"
            if per_clock
            else "no clock frequency could be derived from the timing report"
        )
    # Per-clock fmax only covers paths within one clock. If the design's
    # worst setup slack is worse than every intra-clock slack, a failing
    # path lies elsewhere (between clocks, or another path group), and a
    # per-clock "met" cannot be trusted.
    wns = timing.get("wns_ns")
    intra = [c["wns_ns"] for c in clocks.values() if "wns_ns" in c]
    cross = timing.get("failing_cross_paths") or []
    if verdict and cross:
        verdict = None
        note = (
            "setup fails between clocks or in another path group ("
            + ", ".join(cross[:3])
            + "); per-clock fmax does not cover those paths"
        )
    elif verdict and clocks and wns is not None and wns < 0:
        if not intra or wns < min(intra) - 1e-6:
            verdict = None
            note = (
                f"a setup path outside the per-clock tables fails (WNS {wns} ns), "
                "e.g. between clocks; per-clock fmax does not cover it"
            )
    timing["meets_target"] = verdict
    if note:
        timing["target_note"] = note


def _parse_timing(log: str, clock_period_ns: float | None) -> dict:
    """Extract WNS/TNS/WHS/THS; derive fmax from the implemented clocks.

    fmax comes from Vivado's per-clock tables when the log has them; the
    single-clock XDC period is only a fallback for logs without them.
    """
    timing: dict = {}
    m = _RE_TIMING_TABLE.search(log)
    if m:
        timing["wns_ns"] = float(m.group(1))
        timing["tns_ns"] = float(m.group(2))
        timing["whs_ns"] = float(m.group(3))
        timing["ths_ns"] = float(m.group(4))
    else:
        wns_all = _RE_WNS_INLINE.findall(log)
        if wns_all:
            timing["wns_ns"] = float(wns_all[-1])
        tns_all = _RE_TNS_INLINE.findall(log)
        if tns_all:
            timing["tns_ns"] = float(tns_all[-1])

    wns = timing.get("wns_ns")
    clocks = _parse_clock_tables(log)
    if clocks:
        timing["clocks"] = clocks
    cross = _failing_cross_paths(log)
    if cross:
        timing["failing_cross_paths"] = cross
    timed = [c for c in clocks.values() if "max_freq_mhz" in c]
    if wns is not None:
        timing["meets_timing"] = wns >= 0 and timing.get("whs_ns", 0) >= 0
        if len(timed) == 1:
            timing["period_ns"] = timed[0]["period_ns"]
            timing["max_freq_mhz"] = timed[0]["max_freq_mhz"]
        elif not clocks and clock_period_ns and clock_period_ns > wns:
            timing["period_ns"] = clock_period_ns
            timing["max_freq_mhz"] = round(1000.0 / (clock_period_ns - wns), 2)
    return timing


def _flatten_utilization(nested: dict) -> dict:
    """Convert parse_build_log's {res: {used, total, pct}} to the flat
    {res_used, res_total} shape the nextpnr backend returns."""
    flat: dict = {}
    for res, data in nested.items():
        flat[f"{res}_used"] = data.get("used")
        flat[f"{res}_total"] = data.get("total")
    return flat


def _find_xdc(project_dir: str) -> str | None:
    """Auto-detect a single .xdc constraint file in project_dir."""
    import glob as _glob

    matches = _glob.glob(
        os.path.join(_glob.escape(project_dir), "**/*.xdc"), recursive=True
    )
    if not matches:
        return None
    # Prefer files in root over subdirectories, then shortest path
    matches.sort(key=lambda p: (p.count(os.sep), len(p)))
    return matches[0]


def vivado_place_and_route(
    code: str = "",
    top_module: str = "",
    part: str = "",
    constraints: str = "",
    language: str = "verilog",
    files: dict[str, str] | None = None,
    project_dir: str | None = None,
    work_dir: str | None = None,
    timeout: int = 600,
    return_bitstream_b64: bool = False,
    synth_directive: str = "default",
    place_directive: str = "default",
    route_directive: str = "default",
    phys_opt: bool = False,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Run the full Vivado RTL-to-bitstream flow on the given sources.

    part: full Xilinx part number, e.g. "xc7a35tcpg236-1".
    constraints: XDC text; if omitted and project_dir is used, auto-detects
                 a .xdc file from the project directory.

    synth_directive / place_directive / route_directive: Vivado strategy
                 directives, each one of the corresponding *_DIRECTIVES tuple.
                 "default" leaves the flag off. Sweeping these is how
                 `close_timing` attacks a timing failure on Xilinx parts.
    phys_opt: run phys_opt_design after placement.
    """
    report = make_reporter(progress)

    if not top_module:
        return {
            "success": False,
            "error": "top_module is required.",
            "error_code": "invalid_input",
        }
    top_err = validate_top_module(top_module)
    if top_err:
        return {"success": False, "error": top_err, "error_code": "invalid_input"}
    if not part:
        return {
            "success": False,
            "error": (
                "device (Xilinx part number, e.g. 'xc7a35tcpg236-1') is "
                "required for the Vivado backend. Use a board preset "
                "(e.g. board='basys3') to set it automatically."
            ),
            "error_code": "invalid_input",
        }
    if not _PART_RE.fullmatch(part):
        return {
            "success": False,
            "error": f"Invalid Xilinx part number: '{part}'",
            "error_code": "invalid_input",
        }

    for name, value, allowed in (
        ("synth_directive", synth_directive, SYNTH_DIRECTIVES),
        ("place_directive", place_directive, PLACE_DIRECTIVES),
        ("route_directive", route_directive, ROUTE_DIRECTIVES),
    ):
        if value not in allowed:
            return {
                "success": False,
                "error": (
                    f"Invalid {name} '{value}'. Must be one of: {', '.join(allowed)}."
                ),
                "error_code": "invalid_input",
            }

    vivado_bin = shutil.which("vivado")
    if not vivado_bin:
        return {
            "success": False,
            "error": (
                "'vivado' not found on PATH. Install Vivado and source its "
                "settings script (settings64.sh / settings64.bat)."
            ),
            "error_code": "tool_not_found",
        }

    # Vivado runs with cwd set to the work directory. Anchor project inputs
    # and generated paths to the server's cwd before launching the child.
    if project_dir:
        project_dir = os.path.abspath(project_dir)
    use_persistent = bool(work_dir)
    if use_persistent:
        assert work_dir is not None
        path_err = validate_path_in_roots(work_dir, "work_dir")
        if path_err:
            return {"success": False, "error": path_err, "error_code": "path_security"}
        os.makedirs(work_dir, exist_ok=True)

    def _run_in(tmpdir: str) -> dict:
        tmpdir = os.path.abspath(tmpdir)
        sources, err = resolve_source_inputs(code, files, project_dir, language, tmpdir)
        if err:
            return {"success": False, "error": err, "error_code": "invalid_input"}
        report(0.05, "sources resolved")

        bit_file = os.path.join(tmpdir, "out.bit")
        tcl_file = os.path.join(tmpdir, "build.tcl")

        # Resolve constraints: explicit XDC text > auto-detect from project_dir
        xdc_file: str | None = None
        cst_source = "none"
        if constraints:
            xdc_file = os.path.join(tmpdir, "constraints.xdc")
            with open(xdc_file, "w", encoding="utf-8") as f:
                f.write(constraints)
            cst_source = "provided"
        elif project_dir:
            auto_xdc = _find_xdc(project_dir)
            if auto_xdc:
                xdc_file = auto_xdc
                cst_source = f"auto-detected: {os.path.basename(auto_xdc)}"

        clock_period_ns: float | None = None
        if xdc_file and os.path.isfile(xdc_file):
            with open(xdc_file, "r", encoding="utf-8", errors="replace") as f:
                clock_period_ns = _xdc_clock_period(f.read())

        try:
            script = _generate_tcl(
                sources.paths,
                language,
                top_module,
                part,
                xdc_file,
                bit_file,
                synth_directive,
                place_directive,
                route_directive,
                phys_opt,
                include_dirs=sources.include_dirs,
                defines=sources.defines,
            )
        except ValueError as exc:
            return {"success": False, "error": str(exc), "error_code": "invalid_input"}
        with open(tcl_file, "w", encoding="utf-8") as f:
            f.write(script)

        report(0.1, "running vivado batch flow (synth, place, route, bitstream)")
        try:
            # run_tree, not subprocess.run: on Windows vivado is vivado.bat,
            # so a plain timeout would kill cmd.exe and leave Vivado running
            # (and run() blocked on its output pipe until it finished).
            proc = proctree.run_tree(
                [
                    vivado_bin,
                    "-mode",
                    "batch",
                    "-nolog",
                    "-nojournal",
                    "-source",
                    tcl_file,
                ],
                timeout=timeout,
                cwd=tmpdir,
            )
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "error": f"Vivado flow timed out after {timeout} s.",
                "error_code": "timeout",
            }

        report(0.9, "vivado finished, collecting results")
        log = proc.stdout + "\n" + proc.stderr
        parsed = parse_build_log(log)
        bit_exists = os.path.exists(bit_file)
        ok = proc.returncode == 0 and bit_exists

        log_text, log_truncated = (
            truncate_log(proc.stdout)
            if ok
            else (
                proc.stdout,
                False,
            )
        )

        result: dict = {
            "success": ok,
            "stage": "place_and_route",
            "backend": "vivado",
            "target": "xilinx",
            "device": part,
            "language": language,
            "top_module": top_module,
            "constraints": cst_source,
            "timing": _parse_timing(log, clock_period_ns),
            "utilization": _flatten_utilization(parsed.get("utilization", {})),
            "phases": parsed.get("phase_history", []),
            "warnings": parsed.get("warnings", 0),
            "errors": parsed.get("errors", 0),
            "vivado_log": log_text,
            "stderr": proc.stderr,
            # Same meaning as the nextpnr backend's "routed": routing finished,
            # whether or not a bitstream followed (write_bitstream can still
            # fail on DRC). close_timing ranks attempts on it.
            "routed": ok or bool(_RE_ROUTE_DONE.search(proc.stdout)),
        }
        if log_truncated:
            result["logs_truncated"] = True
        if not ok:
            result["error"] = "Vivado flow failed — see vivado_log/stderr."
            result["error_code"] = "pnr_failed"
        if files:
            result["files"] = list(files.keys())
        if project_dir:
            result["project_dir"] = project_dir
        if use_persistent:
            result["work_dir"] = tmpdir

        # Persist the bitstream and return its path (feeds straight into
        # program_fpga's bitstream_path).
        if ok:
            if use_persistent:
                bitstream_path = bit_file
            else:
                bs_dir = data_root() / "bitstreams"
                bs_dir.mkdir(parents=True, exist_ok=True)
                bs_name = f"{top_module}_xilinx_{uuid4().hex[:8]}.bit"
                bitstream_path = str(bs_dir / bs_name)
                shutil.copyfile(bit_file, bitstream_path)
            result["bitstream_path"] = bitstream_path
            result["bitstream_ext"] = ".bit"
            result["requires_packing"] = False
            if return_bitstream_b64:
                with open(bit_file, "rb") as bf:
                    result["bitstream_b64"] = base64.b64encode(bf.read()).decode(
                        "ascii"
                    )
            report(1.0, "vivado flow complete")

        return result

    if use_persistent:
        assert work_dir is not None
        return _run_in(work_dir)
    with temporary_workspace("vivado_") as tmpdir:
        return _run_in(tmpdir)
