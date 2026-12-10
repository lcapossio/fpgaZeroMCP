# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""
Build log parser for EDA tool output (single-pass architecture).

Supported tools (auto-detected):
  - Yosys (open-source synthesis)
  - nextpnr (open-source place-and-route for iCE40, ECP5, Nexus, Gowin)
  - Vivado (Xilinx/AMD synthesis, implementation, timing)
  - Quartus (Intel/Altera synthesis, fitting, timing)
  - GHDL (VHDL analysis, elaboration, simulation)

Scans build logs in a single pass to extract:
  - Detected tool (the running step of a ghdl -> yosys -> nextpnr flow log)
  - Current build phase with per-phase elapsed line counts
  - Resource utilization (LUTs, FFs, BRAMs, IOs, DSPs, ALMs, ALUTs, MLABs)
  - Yosys cell counts from the final ``stat`` output
  - Timing metrics (Fmax, WNS, TNS, WHS, THS, pulse width, critical path,
    restricted Fmax)
  - Placer/router progress estimation
  - Congestion indicators
  - Accurate warning/error counts (tool-specific patterns)
  - Health assessment with actionable concerns
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Tool detection
# ---------------------------------------------------------------------------

_TOOL_SIGNATURES: list[tuple[str, re.Pattern]] = [
    ("yosys", re.compile(r"Yosys \d|yosys>|Executing \w+ pass", re.I)),
    (
        "nextpnr",
        re.compile(r"nextpnr|Info: (?:Pack|Plac|Rout|Device|Using uarch)", re.I),
    ),
    (
        "vivado",
        re.compile(
            r"Vivado |synth_design|place_design|route_design|write_bitstream", re.I
        ),
    ),
    ("quartus", re.compile(r"quartus_|Quartus |Analysis & Synthesis|Fitter \(", re.I)),
    # GHDL diagnostics name the source file: "tb.vhd:15:5:@100ns:(report note)"
    # from a simulation, "broken.vhd:10:14:error: ..." from analysis.
    ("ghdl", re.compile(r"ghdl|GHDL \d|\.vhdl?:\d+:\d+:", re.I)),
]

# A script that runs one tool after another (ghdl -> yosys -> nextpnr) writes
# one log. The tool that runs later takes over, so phases, utilization and
# timing follow the step that is running rather than staying on the first
# tool's patterns. Only these forward steps switch: a Yosys log can name
# GHDL (the ghdl plugin), and Vivado/Quartus run their whole flow in one tool.
# The switch needs a line the later tool prints itself, not just its name (a
# Yosys log can echo "-o build/nextpnr.json").
_FLOW_ORDER = {"ghdl": 0, "yosys": 1, "nextpnr": 2}
_FLOW_SWITCH: dict[str, re.Pattern] = {
    # The banner line is indented: " Yosys 0.66+94 (git sha1 ...)".
    "yosys": re.compile(r"^(?:\s*Yosys \d+\.\d+\S* \(|(?:\d+\.)+ Executing )"),
    "nextpnr": re.compile(r"^Info: (?:Pack|Plac|Rout|Device|Using uarch)"),
}
_FLOW_SWITCH_FIRST = frozenset(" \tIY0123456789")  # first characters they can match


# ---------------------------------------------------------------------------
# Phase patterns per tool
# ---------------------------------------------------------------------------

_PHASES: dict[str, list[tuple[str, re.Pattern]]] = {
    # Yosys phases never move backwards (see _YOSYS_RANK): synth_* reads
    # its cell library mid-run, re-runs HIERARCHY at the end, and alternates
    # OPT with TECHMAP dozens of times, which made one run bounce through
    # ~50 phase changes and finish on "elaboration".
    "yosys": [
        (
            "read_design",
            re.compile(
                r"Executing \S+ frontend|(?:Parsing|Reading) (?:Verilog|SystemVerilog|VHDL)",
                re.I,
            ),
        ),
        ("elaboration", re.compile(r"Executing (?:HIERARCHY|PROC)\b", re.I)),
        ("synthesis", re.compile(r"Executing SYNTH\w*", re.I)),
        ("optimization", re.compile(r"Executing (?:OPT|FLATTEN|MEMORY)\b", re.I)),
        (
            "mapping",
            re.compile(r"Executing (?:TECHMAP|ABC9?|MAP_\w+|DFFLEGALIZE)", re.I),
        ),
        ("write_output", re.compile(r"Executing (?:WRITE_\w+|\w+ backend)", re.I)),
    ],
    "nextpnr": [
        # "Info: Placing PLLs.." is printed by the ice40 packer, so placement
        # starts at the placer's own messages, not at any "Info: Plac".
        ("packing", re.compile(r"Packing\.\.\.|Info: Pack(?:ing)?\b")),
        (
            "placing",
            re.compile(
                r"Placer|SA placement|Info: Placed \d+ cells"
                r"|Info: Creating initial (?:analytic )?placement"
            ),
        ),
        ("routing", re.compile(r"Router|Routing\.\.\.|Info: Rout")),
        ("timing", re.compile(r"Max frequency|Info: Max frequency")),
        ("bitstream", re.compile(r"Writing bitstream|icepack|ecppack")),
    ],
    # Vivado phases follow the running *command*. Commands are matched only
    # at the start of a line (the Tcl echo "# cmd", "Command: cmd", or a bare
    # "cmd ..."), never mid-line: real logs mention other commands inside a
    # step ("Multithreading enabled for place_design", "refer to the DRC
    # report (report_drc)"). Numbered sub-phases are not used either:
    # place_design prints "Phase 2.5.1 UpdateTiming Before Physical
    # Synthesis" and "Phase 4 Post Placement Optimization", and route_design
    # prints "Intermediate Timing Summary" lines, which made the reported
    # phase thrash between synth/opt/place/timing within one command.
    "vivado": [
        (
            "synth",
            re.compile(
                r"^(?:# |Command: )?synth_design\b|^Starting Synthesis"
                r"|launch_runs.*synth",
                re.I,
            ),
        ),
        (
            "phys_opt",
            re.compile(
                r"^(?:# |Command: )?phys_opt_design\b|^Starting Physical Optimization",
                re.I,
            ),
        ),
        ("opt", re.compile(r"^(?:# |Command: )?opt_design\b", re.I)),
        (
            "place",
            re.compile(r"^(?:# |Command: )?place_design\b|^Starting Placer", re.I),
        ),
        (
            "route",
            re.compile(r"^(?:# |Command: )?route_design\b|^Starting Rout", re.I),
        ),
        (
            "timing",
            re.compile(
                r"^(?:# |Command: )?report_timing_summary\b|Design Timing Summary",
                re.I,
            ),
        ),
        ("drc", re.compile(r"^(?:# |Command: )?report_drc\b|DRC Results", re.I)),
        (
            "write",
            re.compile(
                r"^(?:# |Command: )?write_bitstream\b|\.bit generation"
                r"|Bitstream Generation",
                re.I,
            ),
        ),
    ],
    "quartus": [
        (
            "analysis",
            re.compile(r"Analysis & Elaboration|quartus_map.*--analysis", re.I),
        ),
        (
            "synth",
            re.compile(r"quartus_map|Quartus.*Synthesis|Analysis & Synthesis", re.I),
        ),
        ("fit", re.compile(r"quartus_fit|Fitter \(|Starting Fitter", re.I)),
        ("place", re.compile(r"Fitter.*Placement|quartus_fit.*placement", re.I)),
        ("route", re.compile(r"Fitter.*Routing|quartus_fit.*routing", re.I)),
        # Not a bare "Timing Analyzer": the Fitter prints "Please refer to
        # report_sdc in the Timing Analyzer" while it runs.
        (
            "sta",
            re.compile(
                r"quartus_sta|Running .*Timing Analyzer|TimeQuest|Slow.*Model", re.I
            ),
        ),
        (
            "asm",
            re.compile(
                r"quartus_asm|Assembler|Generating.*\.sof|\.pof generation", re.I
            ),
        ),
        ("eda", re.compile(r"quartus_eda|EDA Netlist Writer", re.I)),
        ("pgm", re.compile(r"quartus_pgm|Programmer", re.I)),
    ],
    "ghdl": [
        ("analyze", re.compile(r"ghdl.*-a\b|Analyzing", re.I)),
        ("elaborate", re.compile(r"ghdl.*-e\b|Elaborating", re.I)),
        ("simulate", re.compile(r"ghdl.*-r\b|Simulating|simulation", re.I)),
    ],
}

# Friendly labels — tool prefix added automatically
_PHASE_LABELS: dict[str, dict[str, str]] = {
    "yosys": {
        "read_design": "Reading design files",
        "elaboration": "Elaborating hierarchy",
        "optimization": "Optimizing logic",
        "synthesis": "Synthesizing for target",
        "mapping": "Technology mapping",
        "write_output": "Writing output",
    },
    "nextpnr": {
        "packing": "Packing primitives",
        "placing": "Placing cells",
        "routing": "Routing nets",
        "timing": "Timing analysis",
        "bitstream": "Generating bitstream",
    },
    "vivado": {
        "synth": "Synthesis",
        "opt": "Logic optimization",
        "phys_opt": "Physical optimization",
        "place": "Placement",
        "route": "Routing",
        "timing": "Timing analysis",
        "drc": "Design rule check",
        "write": "Writing bitstream",
    },
    "quartus": {
        "analysis": "Analysis & Elaboration",
        "synth": "Analysis & Synthesis",
        "fit": "Fitter",
        "place": "Fitter — Placement",
        "route": "Fitter — Routing",
        "sta": "Timing Analyzer (STA)",
        "asm": "Assembler",
        "eda": "EDA Netlist Writer",
        "pgm": "Programmer",
    },
    "ghdl": {
        "analyze": "Analyzing",
        "elaborate": "Elaborating",
        "simulate": "Simulating",
    },
}


# ---------------------------------------------------------------------------
# Warning/error patterns per tool (avoids false positives)
# ---------------------------------------------------------------------------

_ERROR_PATTERNS: dict[str, re.Pattern] = {
    # Frontend errors carry the source position: "top.v:4: ERROR: syntax error".
    # "-- Running command `...`" echoes a script line, not a diagnostic.
    "yosys": re.compile(r"^(?!-- )(?:.+?:\d+: )?ERROR:", re.M),
    "nextpnr": re.compile(r"^ERROR:|Error:", re.M),
    "vivado": re.compile(r"^ERROR:\s|CRITICAL WARNING:", re.M),
    "quartus": re.compile(r"^Error \(\d+\):", re.M),
    # Analysis errors, plus failed assertions/reports from a simulation run:
    # "tb.vhd:16:5:@100ns:(assertion error): unexpected count".
    "ghdl": re.compile(
        r":\d+:\d+:\s*error:|:\d+:\d+:@[^:]*:\((?:assertion|report) (?:error|failure)\)",
        re.I,
    ),
}

_WARNING_PATTERNS: dict[str, re.Pattern] = {
    "yosys": re.compile(r"^Warning:", re.M),
    "nextpnr": re.compile(r"^Warning:|Warning:", re.M),
    "vivado": re.compile(r"^WARNING:\s", re.M),
    # Quartus's own "0 errors, 8 warnings" summary counts critical warnings.
    "quartus": re.compile(r"^(?:Critical )?Warning \(\d+\):", re.M),
    "ghdl": re.compile(
        r":\d+:\d+:\s*warning:|:\d+:\d+:@[^:]*:\((?:assertion|report) warning\)",
        re.I,
    ),
}

# Fallback for unknown tools
_ERROR_FALLBACK = re.compile(r"^(?:ERROR|Error)[:\s]", re.M)
_WARNING_FALLBACK = re.compile(r"^(?:WARNING|Warning)[:\s]", re.M)


# ---------------------------------------------------------------------------
# Utilization patterns per tool
# ---------------------------------------------------------------------------


def _nextpnr_util_row(labels: str) -> re.Pattern:
    """A "Device utilisation" row, "Info: <tab> TRELLIS_COMB:  56/ 24288  0%".
    The label must be a whole cell type: "LUT4" must not match "SB_LUT4", nor
    "DFF" match "SB_DFFER"."""
    return re.compile(rf"(?<![\w$])({labels}):\s*([\d,]+)\s*/\s*([\d,]+)")


# Cell types per family (iCE40 / ECP5 / Nexus / Gowin). ECP5's TRELLIS_RAMW
# is distributed RAM, not block RAM; ECP5 block RAM is DP16KD.
_UTIL_NEXTPNR = [
    (_nextpnr_util_row(r"ICESTORM_LC|TRELLIS_COMB|OXIDE_COMB|LUT4"), "luts", 3),
    (_nextpnr_util_row(r"SB_DFF\w*|TRELLIS_FF|OXIDE_FF|DFF"), "ffs", 3),
    (
        _nextpnr_util_row(
            r"ICESTORM_RAM|SB_RAM\w*|DP16KD|OXIDE_EBR|EBR\w*|BSRAM|BRAM\w*"
        ),
        "brams",
        3,
    ),
    (_nextpnr_util_row(r"SB_IO|TRELLIS_IO|OXIDE_IO|IOB"), "ios", 3),
    (_nextpnr_util_row(r"ICESTORM_DSP|DSP48\w*|MULT18\w*|MUL18\w*"), "dsps", 3),
]


def _vivado_util_row(label_re: str, num: str = r"[\d,]+") -> re.Pattern:
    """Vivado utilization table row, both layouts:
      old:  | Resource | Used | Fixed | Available | Util% |
      new:  | Resource | Used | Fixed | Prohibited | Available | Util% |
    Captures Used and Available; the trailing Util% column anchors the match
    so the optional Prohibited column can't shift what gets captured.
    """
    return re.compile(
        label_re
        + rf"\s*\|\s*({num})\s*\|\s*{num}\s*\|\s*(?:{num}\s*\|\s*)?({num})"
        + r"\s*\|\s*[\d.]+\s*\|"
    )


_UTIL_VIVADO = [
    (_vivado_util_row(r"(?:Slice |CLB )LUTs?"), "luts", 2),
    (_vivado_util_row(r"(?:Slice |CLB )Registers?"), "ffs", 2),
    (_vivado_util_row(r"Block RAM Tile", r"[\d,.]+"), "brams", 2),
    (_vivado_util_row(r"DSPs?"), "dsps", 2),
    (_vivado_util_row(r"Bonded IOB"), "ios", 2),
    (_vivado_util_row(r"URAM"), "urams", 2),
]

_UTIL_QUARTUS = [
    (re.compile(r"Total logic elements?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)"), "les", 2),
    (
        re.compile(r"(?:Total )?ALMs?\s*(?:used)?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)"),
        "alms",
        2,
    ),
    (
        re.compile(
            r"(?:Total )?(?:Adaptive |dedicated )?ALUTs?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)",
            re.I,
        ),
        "aluts",
        2,
    ),
    (
        re.compile(
            r"(?:Total )?(?:dedicated )?registers?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)",
            re.I,
        ),
        "ffs",
        2,
    ),
    (re.compile(r"Total memory bits\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)"), "mem_bits", 2),
    (
        re.compile(
            r"(?:Total )?(?:M\d+K|M\d+|block memory|RAM) blocks?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)",
            re.I,
        ),
        "brams",
        2,
    ),
    (
        re.compile(
            r"(?:Total )?(?:embedded )?(?:DSP|multiplier)\s*(?:block|element)s?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)",
            re.I,
        ),
        "dsps",
        2,
    ),
    (re.compile(r"(?:Total )?pins?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)", re.I), "ios", 2),
    (re.compile(r"(?:Total )?PLLs?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)", re.I), "plls", 2),
    (re.compile(r"MLABs?\s*[;:]\s*([\d,]+)\s*/\s*([\d,]+)", re.I), "mlabs", 2),
]


# ---------------------------------------------------------------------------
# Timing patterns
# ---------------------------------------------------------------------------

# Numbers are captured as \d+(?:\.\d*)? rather than [\d.]+ so a sentence-ending
# period isn't swallowed (Vivado: "Timing Summary WNS=6.361. For the...").
# The clock is quoted and keeps its full net name: 'clk$SB_IO_IN_$glb_clk'
# (iCE40), '$glbnet$clk$TRELLIS_IO_IN' (ECP5), 'u_tx.clk' (Gowin). The
# unquoted form is possessive: backtracking it into [^:]* is quadratic on a
# long line with no colon.
_RE_NEXTPNR_FMAX = re.compile(
    r"Max frequency for clock\s+(?:'(.*?)'\s*|(\w++)[^:]*):\s*(\d+(?:\.\d*)?|\.\d+)\s*MHz"
    r"(?:\s*\((\w+))?"
)
_RE_CRITICAL_PATH = re.compile(r"Critical path[^:]*:\s*(\d+(?:\.\d*)?|\.\d+)\s*ns")
_RE_VIVADO_FMAX = re.compile(
    r"(?:Fmax|Maximum Frequency)\s*[;:=]\s*(\d+(?:\.\d*)?|\.\d+)\s*MHz", re.I
)
_RE_QUARTUS_FMAX = re.compile(r"Fmax\s*[;:]\s*(\d+(?:\.\d*)?|\.\d+)\s*MHz", re.I)
_RE_QUARTUS_RESTRICTED_FMAX = re.compile(
    r"Restricted\s+Fmax\s*[;:]\s*(\d+(?:\.\d*)?|\.\d+)\s*MHz", re.I
)
# "Worst-case setup slack : -0.123" or, from Quartus Pro's quartus_sta,
# "Info (332146): Worst-case setup slack is -0.123".
_RE_QUARTUS_SETUP_SLACK = re.compile(
    r"(?:Worst.case )?[Ss]etup\s+slack\s*(?:[;:]|\bis\b)\s*(-?(?:\d+(?:\.\d*)?|\.\d+))",
    re.I,
)
_RE_QUARTUS_HOLD_SLACK = re.compile(
    r"(?:Worst.case )?[Hh]old\s+slack\s*(?:[;:]|\bis\b)\s*(-?(?:\d+(?:\.\d*)?|\.\d+))",
    re.I,
)
_RE_QUARTUS_MPW_SLACK = re.compile(
    r"Worst.case minimum pulse width slack\s*(?:[;:]|\bis\b)\s*(-?(?:\d+(?:\.\d*)?|\.\d+))",
    re.I,
)
_RE_QUARTUS_NOT_MET = re.compile(
    r"^Critical Warning \(\d+\): Timing requirements not met"
)

# report_timing_summary's "Design Timing Summary": a header row, a dashed
# row, then the values. It is the signoff number; the "WNS=" lines before it
# are placer/router estimates (6.667 estimated vs 6.668 reported).
_RE_VIVADO_SUMMARY_HEADER = re.compile(r"^\s*WNS\(ns\)\s+TNS\(ns\)")
# "NA" where a check was not analysed (no setup paths, say).
_RE_VIVADO_SUMMARY_VALUES = re.compile(r"^\s*(?:-?\d+\.\d+|NA)\s+(?:-?\d+\.\d+|NA)\s")
# Columns of the values row: WNS TNS (2 counts) WHS THS (2 counts) WPWS ...
_VIVADO_SUMMARY_COLUMNS = {
    0: "wns_ns",
    1: "tns_ns",
    4: "whs_ns",
    5: "ths_ns",
    8: "wpws_ns",  # pulse width: a clock faster than the primitive allows
}

_SLACK_PATTERNS = [
    (
        "wns_ns",
        re.compile(r"WNS\s*[\(:=]\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:ns)?\b", re.I),
    ),
    (
        "tns_ns",
        re.compile(r"TNS\s*[\(:=]\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:ns)?\b", re.I),
    ),
    (
        "whs_ns",
        re.compile(r"WHS\s*[\(:=]\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:ns)?\b", re.I),
    ),
    (
        "ths_ns",
        re.compile(r"THS\s*[\(:=]\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:ns)?\b", re.I),
    ),
    (
        "wns_ns",
        re.compile(
            r"Slack\s+histogram.*?worst\s*=?\s*(-?(?:\d+(?:\.\d*)?|\.\d+))", re.I
        ),
    ),
]

_CONGESTION_PATTERNS = [
    ("level", re.compile(r"congestion level\s*[=:]\s*(\w+)", re.I)),
    ("unrouted_nets", re.compile(r"(\d+)\s+unrouted", re.I)),
    ("unrouted_nets", re.compile(r"failed to route (\d+)", re.I)),
    ("budget", re.compile(r"routing budget exceeded", re.I)),
    ("level", re.compile(r"Estimated.*congestion\s*[=:]\s*(\w+)", re.I)),
    ("unrouted_nets", re.compile(r"Routing problems[^:]*:\s*(\d+)", re.I)),
    (
        "level",
        re.compile(r"Interconnect usage\s*[;:]\s*(\d+(?:\.\d*)?|\.\d+)\s*%", re.I),
    ),
]

# Progress estimation
_RE_NEXTPNR_PLACE_ITER = re.compile(r"at t\s*=\s*([\d.e+-]+)", re.I)
_RE_NEXTPNR_ROUTE_PASS = re.compile(r"Pass\s+(\d+)", re.I)
_RE_VIVADO_PHASE_STEP = re.compile(r"Phase\s+(\d+)\.(\d+)", re.I)
_RE_QUARTUS_FIT_PCT = re.compile(r"(\d+)%\s+(?:complete|done)", re.I)

# Yosys
_YOSYS_RANK = {
    "read_design": 0,
    "elaboration": 1,
    "synthesis": 1,  # synth_* runs before its own HIERARCHY step
    "optimization": 2,
    "mapping": 3,
    "write_output": 4,
}
# Numbered step header, "3.1. Executing Verilog-2005 frontend: ..."
_RE_YOSYS_STEP = re.compile(r"^(\d+(?:\.\d+)*)\. ")
_RE_YOSYS_STAT_START = re.compile(r"^(?:\d+(?:\.\d+)*\. )?Printing statistics\.")
_RE_YOSYS_STAT_SECTION = re.compile(r"^=== .+ ===\s*$")
# The cell list of a stat section. Yosys >= 0.5x:
#        72 submodules
#        12   SB_CARRY
# older Yosys:
#    Number of cells:                 69
#      SB_CARRY                       12
# ``stat -hierarchy`` prints two counts per row (with and without
# submodules); the first one is kept.
_RE_YOSYS_CELLS_NEW = re.compile(r"^\s+\d+(?:\s+(?:\d+|-))? (?:cells|submodules)\s*$")
_RE_YOSYS_CELLS_OLD = re.compile(r"^\s+Number of cells:\s+\d+\s*$")
_RE_YOSYS_TYPE_NEW = re.compile(r"^\s+(\d+)(?:\s+(?:\d+|-))?\s{2,}(\S+)\s*$")
_RE_YOSYS_TYPE_OLD = re.compile(r"^\s+(\S+)\s+(\d+)\s*$")
# Bookkeeping cells that aren't hardware.
_YOSYS_IGNORED_CELLS = frozenset({"$scopeinfo"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pi(s: str) -> int:
    """Parse int, stripping commas."""
    return int(s.replace(",", ""))


def _pf(s: str) -> float:
    """Parse float, stripping commas."""
    return float(s.replace(",", ""))


def _make_util(used: float, total: float) -> dict:
    # Not capped at 100: nextpnr prints "ICESTORM_LC: 2790/ 1280 217%" for a
    # design that doesn't fit, and that is what the user needs to see.
    return {
        "used": used,
        "total": total,
        "pct": round(used / total * 100, 1) if total > 0 else 0.0,
    }


# ---------------------------------------------------------------------------
# Single-pass collector
# ---------------------------------------------------------------------------


@dataclass
class _Collector:
    """Accumulates parse results in a single pass over log lines."""

    tool: str = "unknown"
    phase: str = "starting"
    phase_history: list[tuple[str, int]] = field(default_factory=list)
    utilization: dict[str, dict] = field(default_factory=dict)
    timing: dict = field(default_factory=dict)
    slack: dict = field(default_factory=dict)
    congestion: dict = field(default_factory=dict)
    warnings: int = 0
    errors: int = 0
    progress: dict = field(default_factory=dict)
    cell_counts: dict[str, int] = field(default_factory=dict)
    _phase_start_line: int = 0
    _tools_seen: set = field(default_factory=set)
    _place_iters: int = 0
    _route_passes: int = 0
    _yosys_depth: int = 0  # nesting of the last numbered Yosys step
    _yosys_rank: int = -1  # furthest Yosys phase reached
    # 0 outside a Yosys stat, 1 in one, 2/3 in its cell list (new/old layout)
    _stat_state: int = 0
    _vivado_summary: bool = False  # saw the Design Timing Summary header
    # nextpnr clock -> (fmax MHz, PASS/FAIL or None), latest report per clock
    _clocks: dict[str, tuple[float, bool | None]] = field(default_factory=dict)

    def _set_phase(self, name: str, line_no: int) -> None:
        prefixed = f"{self.tool}_{name}" if self.tool not in ("unknown",) else name
        if self.phase_history and self.phase_history[-1][0] == prefixed:
            return
        # Record line count for previous phase
        if self.phase_history:
            prev_name, _ = self.phase_history[-1]
            self.phase_history[-1] = (prev_name, line_no - self._phase_start_line)
        self.phase_history.append((prefixed, 0))
        self.phase = prefixed
        self._phase_start_line = line_no


# Pattern lists per detected tool, precomputed so the per-line processors
# don't rebuild them for every line. "unknown" tries everything.
_ALL_PHASES = [p for tool_phases in _PHASES.values() for p in tool_phases]
_UTIL_BY_TOOL: dict[str, list[tuple[re.Pattern, str, int]]] = {
    "nextpnr": _UTIL_NEXTPNR,
    "vivado": _UTIL_VIVADO,
    "quartus": _UTIL_QUARTUS,
    "unknown": _UTIL_NEXTPNR + _UTIL_VIVADO + _UTIL_QUARTUS,
}
# Every utilization row contains this character ("54/ 5280", "| 20800 |"),
# so lines without it skip the patterns.
_UTIL_HINT = {"nextpnr": "/", "quartus": "/", "vivado": "|"}


def _detect_tool(line: str, seen: set) -> str | None:
    # Tools already seen are skipped: re-matching them can't change the
    # outcome (the first detection already fixed the primary tool) and the
    # signature searches run on every line of a long log.
    for tool, pat in _TOOL_SIGNATURES:
        if tool not in seen and pat.search(line):
            seen.add(tool)
            return tool
    return None


def _process_phase(c: _Collector, line: str, line_no: int) -> None:
    if c.tool == "yosys":
        _process_yosys_phase(c, line, line_no)
        return
    phases = _ALL_PHASES if c.tool == "unknown" else _PHASES.get(c.tool, [])
    for phase_name, pat in phases:
        if pat.search(line):
            c._set_phase(phase_name, line_no)
            return


def _process_yosys_phase(c: _Collector, line: str, line_no: int) -> None:
    if line[:1].isdigit():
        m = _RE_YOSYS_STEP.match(line)
        if m:
            c._yosys_depth = m.group(1).count(".") + 1
            # Step 1 again: another Yosys run starts. A new top-level command
            # after output was written (a write_rtlil checkpoint before
            # synth_*) starts the order over too.
            if m.group(1) == "1" or (
                c._yosys_depth == 1 and c._yosys_rank == _YOSYS_RANK["write_output"]
            ):
                c._yosys_rank = -1
    for phase_name, pat in _PHASES["yosys"]:
        if pat.search(line):
            # A frontend run inside a pass (synth_ice40 reading its
            # cells_sim.v as step 3.1) is not the design being read, and a
            # backend deep inside one (abc9's XAIGER at 3.42.19.3) is not the
            # output; synth_* -json writes the netlist at depth 2 (3.51).
            if phase_name == "read_design" and c._yosys_depth > 1:
                return
            if phase_name == "write_output" and c._yosys_depth > 2:
                return
            rank = _YOSYS_RANK[phase_name]
            if rank < c._yosys_rank:
                return
            c._yosys_rank = rank
            c._set_phase(phase_name, line_no)
            return


def _process_yosys_stat(c: _Collector, line: str) -> None:
    """Cell counts from the last section of the last ``stat`` output, which
    is the whole design ("=== design hierarchy ===") when there are
    submodules and the only module otherwise."""
    if "Printing statistics" in line and _RE_YOSYS_STAT_START.match(line):
        c._stat_state = 1
        c.cell_counts = {}
        return
    if not c._stat_state:
        return
    if _RE_YOSYS_STEP.match(line):  # the next step ends the stat output
        c._stat_state = 0
        return
    if _RE_YOSYS_STAT_SECTION.match(line):
        c._stat_state = 1
        c.cell_counts = {}
        return
    if _RE_YOSYS_CELLS_NEW.match(line):
        c._stat_state = 2
        return
    if _RE_YOSYS_CELLS_OLD.match(line):
        c._stat_state = 3
        return
    if c._stat_state == 2:
        m = _RE_YOSYS_TYPE_NEW.match(line)
        if not m:
            c._stat_state = 1
            return
        count, cell = int(m.group(1)), m.group(2)
    elif c._stat_state == 3:
        m = _RE_YOSYS_TYPE_OLD.match(line)
        if not m:
            c._stat_state = 1
            return
        cell, count = m.group(1), int(m.group(2))
    else:
        return
    if cell not in _YOSYS_IGNORED_CELLS:
        c.cell_counts[cell] = count


def _process_util(c: _Collector, line: str) -> None:
    hint = _UTIL_HINT.get(c.tool)
    if hint is not None and hint not in line:
        return
    for pat, label, ngroups in _UTIL_BY_TOOL.get(c.tool, ()):
        m = pat.search(line)
        if m:
            if ngroups == 3:
                c.utilization[label] = _make_util(_pi(m.group(2)), _pi(m.group(3)))
            elif label == "brams" and c.tool == "vivado":
                c.utilization[label] = _make_util(_pf(m.group(1)), _pf(m.group(2)))
            else:
                c.utilization[label] = _make_util(_pi(m.group(1)), _pi(m.group(2)))


def _record_nextpnr_clock(
    c: _Collector, clock: str, fmax: float, passed: bool | None
) -> None:
    """nextpnr reports each clock on its own line, once after placement and
    again after routing. Timing is met only if every clock passes, and a
    failing clock is the one reported."""
    c._clocks[clock] = (fmax, passed)
    failing = next(((n, f) for n, (f, p) in c._clocks.items() if p is False), None)
    c.timing["clock"], c.timing["fmax_mhz"] = failing or (clock, fmax)
    verdicts = [p for _, p in c._clocks.values() if p is not None]
    if verdicts:
        c.timing["met"] = all(verdicts)
    else:
        c.timing.pop("met", None)
    if len(c._clocks) > 1:
        c.timing["clocks"] = {
            n: {"fmax_mhz": f, **({"met": p} if p is not None else {})}
            for n, (f, p) in c._clocks.items()
        }


def _process_timing(c: _Collector, line: str) -> None:
    # nextpnr Fmax
    m = _RE_NEXTPNR_FMAX.search(line)
    if m:
        _record_nextpnr_clock(
            c,
            m.group(1) if m.group(1) is not None else m.group(2),
            float(m.group(3)),
            m.group(4).upper() == "PASS" if m.group(4) else None,
        )
        return

    if c.tool == "quartus" and _RE_QUARTUS_NOT_MET.search(line):
        c.timing["met"] = False
        return

    # Critical path
    m = _RE_CRITICAL_PATH.search(line)
    if m:
        c.timing["critical_path_ns"] = float(m.group(1))
        return

    # Quartus Restricted Fmax, before the plain Fmax patterns (Vivado's
    # included) that would also match it.
    if c.tool in ("quartus", "unknown"):
        m = _RE_QUARTUS_RESTRICTED_FMAX.search(line)
        if m:
            c.timing["restricted_fmax_mhz"] = float(m.group(1))
            return

    if c.tool in ("vivado", "unknown"):
        m = _RE_VIVADO_FMAX.search(line)
        if m:
            c.timing["fmax_mhz"] = float(m.group(1))
            return

    # Quartus wording; other tools' logs can quote it (a simulation report).
    if c.tool not in ("quartus", "unknown"):
        return
    m = _RE_QUARTUS_FMAX.search(line)
    if m:
        c.timing["fmax_mhz"] = float(m.group(1))
        return

    # Setup/hold slack
    m = _RE_QUARTUS_SETUP_SLACK.search(line)
    if m:
        c.timing["setup_slack_ns"] = float(m.group(1))
        return
    m = _RE_QUARTUS_HOLD_SLACK.search(line)
    if m:
        c.timing["hold_slack_ns"] = float(m.group(1))
        return
    m = _RE_QUARTUS_MPW_SLACK.search(line)
    if m:
        c.timing["min_pulse_width_slack_ns"] = float(m.group(1))


def _process_slack(c: _Collector, line: str) -> None:
    if c.tool == "vivado":
        if _RE_VIVADO_SUMMARY_HEADER.match(line):
            c._vivado_summary = True
            return
        if c._vivado_summary:
            if _RE_VIVADO_SUMMARY_VALUES.match(line):
                c._vivado_summary = False
                values = line.split()
                for col, key in _VIVADO_SUMMARY_COLUMNS.items():
                    try:
                        c.slack[key] = float(values[col])
                    except (IndexError, ValueError):
                        # "NA": not analysed. The table is the signoff
                        # result, so an earlier estimate doesn't stand.
                        c.slack.pop(key, None)
            elif not re.match(r"\s*(?:-{3,}|$)", line):
                c._vivado_summary = False  # not the table after all
            return
    for key, pat in _SLACK_PATTERNS:
        m = pat.search(line)
        if m:
            c.slack[key] = float(m.group(1))


def _process_congestion(c: _Collector, line: str) -> None:
    for kind, pat in _CONGESTION_PATTERNS:
        m = pat.search(line)
        if m:
            if kind == "unrouted_nets":
                c.congestion["unrouted_nets"] = int(m.group(1))
            elif kind == "budget":
                c.congestion["budget_exceeded"] = True
            elif kind == "level":
                c.congestion["level"] = m.group(1)


def _process_errors_warnings(c: _Collector, line: str) -> None:
    err_pat = _ERROR_PATTERNS.get(c.tool, _ERROR_FALLBACK)
    warn_pat = _WARNING_PATTERNS.get(c.tool, _WARNING_FALLBACK)
    if err_pat.search(line):
        c.errors += 1
    if warn_pat.search(line):
        c.warnings += 1


def _process_progress(c: _Collector, line: str) -> None:
    # nextpnr placer iterations
    if c.tool == "nextpnr" and "placing" in c.phase:
        m = _RE_NEXTPNR_PLACE_ITER.search(line)
        if m:
            c._place_iters += 1
            c.progress["placer_iterations"] = c._place_iters

    # nextpnr router passes
    if c.tool == "nextpnr" and "routing" in c.phase:
        m = _RE_NEXTPNR_ROUTE_PASS.search(line)
        if m:
            c._route_passes = int(m.group(1))
            c.progress["router_pass"] = c._route_passes

    # Vivado phase steps
    if c.tool == "vivado":
        m = _RE_VIVADO_PHASE_STEP.search(line)
        if m:
            c.progress["vivado_phase"] = f"{m.group(1)}.{m.group(2)}"

    # Quartus fitter %
    if c.tool == "quartus":
        m = _RE_QUARTUS_FIT_PCT.search(line)
        if m:
            c.progress["fitter_pct"] = int(m.group(1))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


_METRIC_PROCESSORS = (
    _process_util,
    _process_timing,
    _process_slack,
    _process_congestion,
    _process_errors_warnings,
    _process_progress,
)


class BuildLogParser:
    """Incremental build log parser.

    feed() any number of chunks, each holding only complete lines; result()
    may be called at any point and does not disturb the parser state. Feeding
    a log in pieces gives the same result as parsing it in one go, so a build
    monitor can parse each new stretch of a growing log exactly once instead
    of re-reading the whole file on every status poll.
    """

    def __init__(self) -> None:
        self._c = _Collector()
        self._lines = 0

    def feed(self, text: str) -> None:
        """Parse a chunk of complete lines (a trailing partial line would be
        parsed as if it were complete — callers must split on newlines)."""
        c = self._c
        for line in text.splitlines():
            # Tool detection: the first match sets the tool; a later step of
            # a ghdl -> yosys -> nextpnr flow takes over (see _FLOW_ORDER).
            detected = _detect_tool(line, c._tools_seen)
            if c.tool == "unknown":
                if detected:
                    c.tool = detected
            elif _FLOW_ORDER.get(c.tool, 99) < 2 and line[:1] in _FLOW_SWITCH_FIRST:
                for tool, pat in _FLOW_SWITCH.items():
                    if _FLOW_ORDER[tool] > _FLOW_ORDER[c.tool] and pat.match(line):
                        c.tool = tool
                        break

            _process_phase(c, line, self._lines)
            if c.tool == "yosys":
                _process_yosys_stat(c, line)

            # Metrics (only relevant patterns based on detected tool)
            for process in _METRIC_PROCESSORS:
                try:
                    process(c, line)
                except ValueError:
                    # A number a pattern matched but float()/int() rejects
                    # (odd tool output). Skip that metric for this line rather
                    # than failing build_status for the rest of the build.
                    pass
            self._lines += 1

    def skip(self) -> None:
        """Note that part of the log was skipped and the next chunk does not
        follow the last one: a table or list the head ended inside is not
        continued by whatever comes after the gap."""
        c = self._c
        c._stat_state = 0
        c._vivado_summary = False

    def result(self) -> dict:
        """Structured results for everything fed so far."""
        c = self._c

        # Phase history as list of dicts with names and line counts; the
        # current (last) phase runs to the end of what has been fed.
        phase_names = [name for name, _ in c.phase_history]
        phase_detail = [
            {"phase": name, "lines": count} for name, count in c.phase_history
        ]
        if phase_detail:
            phase_detail[-1]["lines"] = self._lines - c._phase_start_line

        # Phase label
        tool_labels = _PHASE_LABELS.get(c.tool, {})
        # Strip tool prefix for label lookup
        raw_phase = c.phase
        if c.tool != "unknown" and raw_phase.startswith(c.tool + "_"):
            raw_phase = raw_phase[len(c.tool) + 1 :]
        label = tool_labels.get(raw_phase, c.phase)
        if c.tool not in ("unknown",):
            label = f"{c.tool.capitalize()}: {label}" if label != c.phase else c.phase

        health = _assess_health(
            c.phase, c.utilization, c.timing, c.slack, c.congestion, c.errors
        )

        # Copies: the collector keeps accumulating after this result is
        # handed out, and callers are free to modify what they receive.
        result: dict = {
            "tool": c.tool,
            "phase": c.phase,
            "phase_label": label,
            "phase_history": phase_names,
            "phase_detail": phase_detail,
            "utilization": {k: dict(v) for k, v in c.utilization.items()},
            "health": health,
        }
        if c.timing:
            result["timing"] = dict(c.timing)
            if "clocks" in c.timing:
                result["timing"]["clocks"] = {
                    k: dict(v) for k, v in c.timing["clocks"].items()
                }
        if c.slack:
            result["slack"] = dict(c.slack)
        if c.congestion:
            result["congestion"] = dict(c.congestion)
        if c.progress:
            result["progress"] = dict(c.progress)
        if c.cell_counts:
            result["cell_counts"] = dict(c.cell_counts)
        if len(c._tools_seen) > 1:
            result["tools_detected"] = sorted(c._tools_seen)
        result["warnings"] = c.warnings
        result["errors"] = c.errors

        return result


def parse_build_log(log_text: str) -> dict:
    """Parse a build log in a single pass and return structured results.

    Auto-detects the EDA tool and applies only relevant patterns.
    """
    parser = BuildLogParser()
    parser.feed(log_text)
    return parser.result()


# ---------------------------------------------------------------------------
# Health assessment
# ---------------------------------------------------------------------------


def _assess_health(
    phase: str,
    utilization: dict,
    timing: dict,
    slack: dict,
    congestion: dict,
    errors: int,
) -> dict:
    """Produce a health summary with status and any concerns."""
    status = "ok"
    concerns: list[str] = []

    if errors > 0:
        status = "error"
        concerns.append(f"{errors} error(s) in log")

    # High utilization
    for res, data in utilization.items():
        pct = data.get("pct", 0)
        # used > total, not pct > 100: 1/0 has no percentage and 24289/24288
        # rounds to 100.0, yet neither fits.
        if data.get("used", 0) > data.get("total", 0):
            status = "critical" if status != "error" else status
            concerns.append(
                f"{res} utilization at {pct}% ({data['used']}/{data['total']})"
                " — over capacity, the design does not fit this device"
            )
        elif pct > 95:
            status = "critical" if status != "error" else status
            concerns.append(
                f"{res} utilization at {pct}% — nearly full, expect congestion"
            )
        elif pct > 80:
            if status == "ok":
                status = "warning"
            concerns.append(f"{res} utilization at {pct}% — getting tight")

    # Timing — Fmax met flag (nextpnr)
    if timing.get("met") is False:
        status = "critical" if status != "error" else status
        if "fmax_mhz" in timing:
            concerns.append(
                f"Timing FAILED — Fmax {timing['fmax_mhz']} MHz "
                f"does not meet constraint"
            )
        else:
            concerns.append("Timing FAILED — timing requirements not met")

    # Timing — Quartus setup slack
    setup_slack = timing.get("setup_slack_ns")
    if setup_slack is not None and setup_slack < 0:
        status = "critical" if status != "error" else status
        concerns.append(f"Setup slack = {setup_slack} ns — timing violated")
    elif setup_slack is not None and setup_slack < 0.5:
        if status == "ok":
            status = "warning"
        concerns.append(f"Setup slack = {setup_slack} ns — very tight margin")

    # Hold slack (Quartus worst-case hold, Vivado WHS)
    for hold_slack in (timing.get("hold_slack_ns"), slack.get("whs_ns")):
        if hold_slack is not None and hold_slack < 0:
            status = "critical" if status != "error" else status
            concerns.append(f"Hold slack = {hold_slack} ns — hold violation")

    # Pulse width (Quartus minimum pulse width, Vivado WPWS)
    for pws in (timing.get("min_pulse_width_slack_ns"), slack.get("wpws_ns")):
        if pws is not None and pws < 0:
            status = "critical" if status != "error" else status
            concerns.append(
                f"Pulse width slack = {pws} ns — the clock is faster than the "
                "device primitives allow"
            )

    # Slack — Vivado WNS
    wns = slack.get("wns_ns")
    if wns is not None and wns < 0:
        status = "critical" if status != "error" else status
        concerns.append(f"WNS = {wns} ns — timing violated")
    elif wns is not None and wns < 0.5:
        if status == "ok":
            status = "warning"
        concerns.append(f"WNS = {wns} ns — very tight margin")

    # Congestion
    unrouted = congestion.get("unrouted_nets", 0)
    if unrouted > 0:
        status = "critical" if status != "error" else status
        concerns.append(f"{unrouted} unrouted net(s) — routing congestion")
    if congestion.get("budget_exceeded"):
        status = "critical" if status != "error" else status
        concerns.append("Routing budget exceeded")

    if not concerns:
        concerns.append("No issues detected")

    return {"status": status, "concerns": concerns}
