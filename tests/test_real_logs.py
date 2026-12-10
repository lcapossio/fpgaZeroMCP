"""build_parser against real, captured tool logs.

The other parser tests use hand-written excerpts, which only prove the
regexes match what the test author expected. These fixtures are real output
(hostname and paths scrubbed), so they catch formats nobody anticipated:
the ``WNS=6.361.`` crash and the phase thrashing both only showed up here.

Fixtures (tests/fixtures/logs/):
  vivado_2025.2_uart_tx_impl.log    -- non-project batch flow, uart_tx on
      xc7a35t: synth_design, opt_design, place_design, route_design,
      report_utilization, report_timing_summary. 10 ns clock, met.
  vivado_2025.2_opt_design_error.log -- the same flow dying in opt_design
      with ERROR [Synth 20-411] (stale .Xil state).
  vivado_2025.2_mul_timing_fail.log -- vivado -log file of an unpipelined
      24x24 multiplier at 2 ns on xc7a35t: WNS -3.664, pulse width violated,
      write_bitstream stopped by DRC NSTD-1/UCIO-1 (no pin constraints).
  quartus_pro_26.1_agilex3_timing_fail.log -- quartus_sh --flow compile of a
      24x24 multiplier in logic at 1.5 ns: setup/hold met, minimum pulse
      width violated ("Timing requirements not met"), 8 warnings.
  oss-cad-suite-20260616_flow_ice40_up5k_uart.log -- one script running
      Yosys 0.66 synth_ice40 then nextpnr-ice40 0.10 (up5k), timing met.
  yosys_0.33_synth_ice40_uart.log -- the same synthesis on Yosys 0.33, whose
      stat output has the older "Number of cells:" layout.
  yosys_0.66_syntax_error.log -- read_verilog failing on a syntax error.
  nextpnr_0.10_ice40_hx8k_timing_fail.log -- 24x24 multiplier at 100 MHz,
      routed at 56.37 MHz ("ERROR: Max frequency ... FAIL").
  nextpnr_0.10_ice40_hx1k_too_big.log -- 32x32 multiplier on an hx1k:
      217% of the logic cells, placement fails.
  nextpnr_0.10_ecp5_25k_uart.log / nextpnr_0.10_gowin_gw1nr9_uart.log --
      the uart on ECP5 (nextpnr-ecp5) and Gowin (nextpnr-himbaechel).
  ghdl_6.0-dev_sim_assertion_error.log -- ghdl -r of a testbench whose
      assertion fails ("(assertion error): unexpected count").
  ghdl_6.0-dev_analyze_error.log -- ghdl -a on an undeclared signal.

Expected values are read from the log text (the numbers a person reading the
log would quote), never copied from parser output.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fpgazero_mcp.tools.build_parser import BuildLogParser, parse_build_log

LOGS = Path(__file__).parent / "fixtures" / "logs"


def _read(name: str) -> str:
    return (LOGS / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def impl_log() -> str:
    return _read("vivado_2025.2_uart_tx_impl.log")


@pytest.fixture(scope="module")
def impl(impl_log: str) -> dict:
    return parse_build_log(impl_log)


class TestVivadoImplLog:
    def test_tool(self, impl: dict) -> None:
        assert impl["tool"] == "vivado"

    def test_phase_sequence_follows_commands(self, impl: dict) -> None:
        # One entry per command. Sub-phase names ("... Physical Synthesis",
        # "Post Placement Optimization", "Intermediate Timing Summary") used
        # to bounce this through 36 transitions.
        assert impl["phase_history"] == [
            "vivado_synth",
            "vivado_opt",
            "vivado_place",
            "vivado_route",
            "vivado_timing",
        ]
        assert impl["phase"] == "vivado_timing"

    def test_phase_line_counts_cover_log(self, impl: dict, impl_log: str) -> None:
        detail = impl["phase_detail"]
        assert [d["phase"] for d in detail] == impl["phase_history"]
        assert all(d["lines"] > 0 for d in detail)
        # Lines before the first phase (banner, read_verilog) aren't counted.
        first_phase_line = next(
            i
            for i, line in enumerate(impl_log.splitlines())
            if line.startswith("# synth_design")
        )
        assert sum(d["lines"] for d in detail) == (
            len(impl_log.splitlines()) - first_phase_line
        )

    def test_utilization(self, impl: dict) -> None:
        u = impl["utilization"]
        assert u["luts"] == {"used": 24, "total": 20800, "pct": 0.1}
        assert u["ffs"] == {"used": 26, "total": 41600, "pct": 0.1}
        assert u["brams"]["used"] == 0 and u["brams"]["total"] == 50
        assert u["dsps"] == {"used": 0, "total": 90, "pct": 0.0}
        assert u["ios"]["total"] == 106

    def test_slack_is_signoff_value(self, impl: dict) -> None:
        # The log has WNS=6.361 (placement estimate) and WNS=6.667 / WHS=0.168
        # (router estimate) before report_timing_summary's Design Timing
        # Summary table, which reports 6.668 / 0.169 / WPWS 4.500.
        assert impl["slack"] == {
            "wns_ns": 6.668,
            "tns_ns": 0.0,
            "whs_ns": 0.169,
            "ths_ns": 0.0,
            "wpws_ns": 4.5,
        }

    def test_counts_and_health(self, impl: dict) -> None:
        assert impl["warnings"] == 16
        assert impl["errors"] == 0
        assert impl["health"]["status"] == "ok"

    @pytest.mark.parametrize("lines_per_feed", [1, 7, 100, 10_000])
    def test_incremental_feed_matches_whole(
        self, impl: dict, impl_log: str, lines_per_feed: int
    ) -> None:
        # build_status feeds whole lines in poll-sized batches.
        lines = impl_log.splitlines(keepends=True)
        p = BuildLogParser()
        for i in range(0, len(lines), lines_per_feed):
            p.feed("".join(lines[i : i + lines_per_feed]))
        assert p.result() == impl


class TestVivadoErrorLog:
    @pytest.fixture(scope="class")
    def result(self) -> dict:
        return parse_build_log(_read("vivado_2025.2_opt_design_error.log"))

    def test_stops_in_failing_command(self, result: dict) -> None:
        assert result["tool"] == "vivado"
        assert result["phase_history"] == ["vivado_synth", "vivado_opt"]
        assert result["phase"] == "vivado_opt"

    def test_error_reported(self, result: dict) -> None:
        assert result["errors"] == 1
        assert result["warnings"] == 1
        assert result["health"]["status"] == "error"
        assert result["utilization"] == {}


def _feed_in_pieces(text: str, lines_per_feed: int) -> dict:
    lines = text.splitlines(keepends=True)
    p = BuildLogParser()
    for i in range(0, len(lines), lines_per_feed):
        p.feed("".join(lines[i : i + lines_per_feed]))
    return p.result()


# Logs whose parse carries state across lines (Yosys stat blocks and step
# depth, the Vivado summary table, the Yosys -> nextpnr tool switch).
@pytest.mark.parametrize(
    "name",
    [
        "oss-cad-suite-20260616_flow_ice40_up5k_uart.log",
        "yosys_0.33_synth_ice40_uart.log",
        "vivado_2025.2_mul_timing_fail.log",
        "quartus_pro_26.1_agilex3_timing_fail.log",
    ],
)
@pytest.mark.parametrize("lines_per_feed", [1, 3, 64])
def test_incremental_feed_matches_whole(name: str, lines_per_feed: int) -> None:
    text = _read(name)
    assert _feed_in_pieces(text, lines_per_feed) == parse_build_log(text)


ICE40_UART_YOSYS_PHASES = [
    "yosys_read_design",
    "yosys_synthesis",
    "yosys_elaboration",
    "yosys_optimization",
    "yosys_mapping",
    "yosys_write_output",
]


class TestVivadoTimingFail:
    @pytest.fixture(scope="class")
    def result(self) -> dict:
        return parse_build_log(_read("vivado_2025.2_mul_timing_fail.log"))

    def test_phases(self, result: dict) -> None:
        assert result["phase_history"] == [
            "vivado_synth",
            "vivado_opt",
            "vivado_place",
            "vivado_route",
            "vivado_timing",
            "vivado_write",
        ]

    def test_slack_from_design_timing_summary(self, result: dict) -> None:
        # The router's last estimate is WNS=-3.665 / TNS=-224.169; the
        # signoff table says -3.664 / -224.090, WHS 0.774, WPWS -1.687.
        assert result["slack"] == {
            "wns_ns": -3.664,
            "tns_ns": -224.09,
            "whs_ns": 0.774,
            "ths_ns": 0.0,
            "wpws_ns": -1.687,
        }

    def test_utilization(self, result: dict) -> None:
        u = result["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (0, 20800)
        assert (u["ffs"]["used"], u["ffs"]["total"]) == (17, 41600)
        assert (u["dsps"]["used"], u["dsps"]["total"]) == (2, 90)
        assert (u["ios"]["used"], u["ios"]["total"]) == (97, 106)

    def test_errors_and_health(self, result: dict) -> None:
        # ERROR: DRC NSTD-1, DRC UCIO-1, Vivado 12-1345, Common 17-39.
        assert result["errors"] == 4
        assert result["warnings"] == 3
        concerns = " | ".join(result["health"]["concerns"])
        assert result["health"]["status"] == "error"
        assert "WNS = -3.664 ns" in concerns
        assert "Pulse width slack = -1.687 ns" in concerns


class TestQuartusProTimingFail:
    @pytest.fixture(scope="class")
    def result(self) -> dict:
        return parse_build_log(_read("quartus_pro_26.1_agilex3_timing_fail.log"))

    def test_phases(self, result: dict) -> None:
        # The Fitter's "refer to report_sdc in the Timing Analyzer" message
        # used to put an "sta" phase in the middle of fitting.
        assert result["tool"] == "quartus"
        assert result["phase_history"] == [
            "quartus_synth",
            "quartus_fit",
            "quartus_place",
            "quartus_route",
            "quartus_sta",
            "quartus_asm",
        ]

    def test_counts_match_quartus_summary(self, result: dict) -> None:
        # "Quartus Prime Full Compilation was successful. 0 errors, 8 warnings"
        # (2 warnings + 6 critical warnings).
        assert result["errors"] == 0
        assert result["warnings"] == 8

    def test_timing(self, result: dict) -> None:
        # "Worst-case setup slack is 0.840", "... hold slack is 0.100",
        # "Critical Warning (332148): Timing requirements not met",
        # "Worst-case minimum pulse width slack is -0.910".
        assert result["timing"] == {
            "setup_slack_ns": 0.84,
            "hold_slack_ns": 0.1,
            "met": False,
            "min_pulse_width_slack_ns": -0.91,
        }
        assert result["health"]["status"] == "critical"


class TestOssFlowIce40:
    """Yosys and nextpnr output in one log, as a start_build script writes."""

    @pytest.fixture(scope="class")
    def result(self) -> dict:
        return parse_build_log(_read("oss-cad-suite-20260616_flow_ice40_up5k_uart.log"))

    def test_tool_follows_running_step(self, result: dict) -> None:
        assert result["tool"] == "nextpnr"
        assert result["tools_detected"] == ["nextpnr", "yosys"]

    def test_phases(self, result: dict) -> None:
        # Yosys used to bounce through ~50 phase changes (its cell library
        # parsed mid-synthesis, OPT/TECHMAP alternating, a final HIERARCHY).
        assert result["phase_history"] == ICE40_UART_YOSYS_PHASES + [
            "nextpnr_packing",
            "nextpnr_placing",
            "nextpnr_timing",  # post-placement estimate
            "nextpnr_routing",
            "nextpnr_timing",
        ]
        # Output starts at "3.51. Executing JSON backend." (line 1642) and
        # runs to nextpnr's "Info: Packing constants.." (1649), not at abc9's
        # internal "3.42.19.3. Executing XAIGER backend." (1397).
        detail = result["phase_detail"]
        assert detail[5] == {"phase": "yosys_write_output", "lines": 7}

    def test_yosys_cell_counts(self, result: dict) -> None:
        # The stat block of synth_ice40 (step 3.49).
        assert result["cell_counts"] == {
            "SB_CARRY": 12,
            "SB_DFFER": 19,
            "SB_DFFES": 1,
            "SB_DFFR": 4,
            "SB_DFFS": 1,
            "SB_LUT4": 35,
        }

    def test_nextpnr_utilization(self, result: dict) -> None:
        u = result["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (54, 5280)
        assert (u["ios"]["used"], u["ios"]["total"]) == (14, 39)
        assert (u["brams"]["used"], u["brams"]["total"]) == (0, 30)  # ICESTORM_RAM
        assert (u["dsps"]["used"], u["dsps"]["total"]) == (0, 8)  # ICESTORM_DSP

    def test_timing_keeps_full_clock_name(self, result: dict) -> None:
        assert result["timing"] == {
            "clock": "clk$SB_IO_IN_$glb_clk",
            "fmax_mhz": 86.47,  # routed; 95.49 was the placement estimate
            "met": True,
        }

    def test_counts(self, result: dict) -> None:
        # nextpnr's "1 warning, 0 errors" (no PCF file).
        assert result["warnings"] == 1
        assert result["errors"] == 0
        assert result["health"]["status"] == "ok"


class TestYosysLogs:
    def test_old_stat_layout(self) -> None:
        r = parse_build_log(_read("yosys_0.33_synth_ice40_uart.log"))
        assert r["tool"] == "yosys"
        assert r["phase_history"] == ICE40_UART_YOSYS_PHASES
        assert r["phase"] == "yosys_write_output"
        # "3.49. Executing JSON backend." is line 1288 of 1292.
        assert r["phase_detail"][-1] == {"phase": "yosys_write_output", "lines": 5}
        assert r["cell_counts"] == {
            "SB_CARRY": 12,
            "SB_DFFER": 21,
            "SB_DFFES": 1,
            "SB_DFFR": 1,
            "SB_LUT4": 34,
        }

    def test_syntax_error(self) -> None:
        # "syntax_err.v:4: ERROR: syntax error, unexpected TOK_ENDMODULE"
        r = parse_build_log(_read("yosys_0.66_syntax_error.log"))
        assert r["phase"] == "yosys_read_design"
        assert r["errors"] == 1
        assert r["health"]["status"] == "error"


class TestNextpnrLogs:
    def test_ice40_timing_fail(self) -> None:
        r = parse_build_log(_read("nextpnr_0.10_ice40_hx8k_timing_fail.log"))
        assert r["timing"] == {
            "clock": "clk$SB_IO_IN_$glb_clk",
            "fmax_mhz": 56.37,
            "met": False,
        }
        u = r["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (1611, 7680)
        assert (u["ios"]["used"], u["ios"]["total"]) == (97, 206)
        # "1 warning, 1 error": the failed check is printed as an ERROR.
        assert (r["warnings"], r["errors"]) == (1, 1)
        assert any("Timing FAILED" in c for c in r["health"]["concerns"])

    def test_ice40_over_capacity(self) -> None:
        # "ICESTORM_LC: 2790/ 1280 217%", "SB_IO: 129/ 96 134%", then
        # "ERROR: Unable to place cell ...".
        r = parse_build_log(_read("nextpnr_0.10_ice40_hx1k_too_big.log"))
        u = r["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (2790, 1280)
        assert u["luts"]["pct"] > 200  # was capped at 100.0 ("nearly full")
        assert (u["ios"]["used"], u["ios"]["total"]) == (129, 96)
        assert r["phase"] == "nextpnr_placing"
        assert r["errors"] == 1
        concerns = " | ".join(r["health"]["concerns"])
        assert "luts utilization" in concerns and "over capacity" in concerns
        assert "nearly full" not in concerns

    def test_ecp5(self) -> None:
        r = parse_build_log(_read("nextpnr_0.10_ecp5_25k_uart.log"))
        # The clock name starts with "$", which the old \w+ capture missed,
        # so ECP5 builds reported no timing at all.
        assert r["timing"] == {
            "clock": "$glbnet$clk$TRELLIS_IO_IN",
            "fmax_mhz": 226.24,
            "met": True,
        }
        u = r["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (56, 24288)  # TRELLIS_COMB
        assert (u["ffs"]["used"], u["ffs"]["total"]) == (25, 24288)
        # Block RAM is DP16KD (0/56), not distributed TRELLIS_RAMW (0/3036).
        assert (u["brams"]["used"], u["brams"]["total"]) == (0, 56)
        assert (u["dsps"]["used"], u["dsps"]["total"]) == (0, 28)
        assert (u["ios"]["used"], u["ios"]["total"]) == (14, 197)
        assert r["phase_history"] == [
            "nextpnr_packing",
            "nextpnr_placing",
            "nextpnr_timing",
            "nextpnr_routing",
            "nextpnr_timing",
        ]

    def test_gowin(self) -> None:
        r = parse_build_log(_read("nextpnr_0.10_gowin_gw1nr9_uart.log"))
        assert r["tool"] == "nextpnr"
        assert r["timing"] == {"clock": "u_tx.clk", "fmax_mhz": 220.56, "met": True}
        u = r["utilization"]
        assert (u["luts"]["used"], u["luts"]["total"]) == (52, 8640)
        assert (u["ffs"]["used"], u["ffs"]["total"]) == (25, 6480)
        assert (u["brams"]["used"], u["brams"]["total"]) == (0, 26)  # BSRAM
        assert (u["ios"]["used"], u["ios"]["total"]) == (14, 276)
        assert r["phase_history"][:2] == ["nextpnr_packing", "nextpnr_placing"]


class TestGhdlLogs:
    def test_failed_assertion_is_an_error(self) -> None:
        r = parse_build_log(_read("ghdl_6.0-dev_sim_assertion_error.log"))
        assert r["tool"] == "ghdl"
        assert r["phase"] == "ghdl_simulate"
        assert r["errors"] == 1
        assert r["health"]["status"] == "error"

    def test_analysis_error_before_tool_name(self) -> None:
        # The diagnostic comes before the line naming ghdl; it used to be
        # read with the unknown-tool patterns and missed.
        r = parse_build_log(_read("ghdl_6.0-dev_analyze_error.log"))
        assert r["tool"] == "ghdl"
        assert r["errors"] == 1
        # Nothing in the log names the step (no "ghdl -a" echo).
        assert r["phase"] == "starting"
