# timing.py — timing-closure sweep

`place_and_route` is a single shot. When it comes back under the clock target,
nothing in the toolchain says what to try next, so a client ends up hand-rolling
a loop — re-paying full synthesis on every iteration and inventing its own
comparison of the results. `close_timing` is that loop, done properly.

## Entry point

```python
from fpgazero_mcp.tools.timing import close_timing

close_timing(
    code=...,              # or files={...} / project_dir="..."
    top_module="top",
    board="icebreaker",    # or target/device/package
    target_mhz=None,       # defaults to the board preset's clock
    max_attempts=0,        # 0 = per-backend default (4 nextpnr, 3 Vivado)
    seeds=None,            # nextpnr placer seeds
    strategies=None,       # Vivado strategy names
    stop_when_met=True,
    timeout=300,           # PER ATTEMPT
)
```

## What varies per backend

| Backend | Knob | Cost per attempt | Synthesis |
|---|---|---|---|
| nextpnr | `--seed N` | seconds | **once**, then reused |
| Vivado | strategy directives | minutes | every attempt |

Placer seeds use the same synthesis inputs. The nextpnr path passes
`reuse_netlist=True` for the remaining attempts against one shared
`work_dir`. When the caller supplies a `work_dir` that already holds a netlist,
reuse is attempted from the first attempt too: `place_and_route` records a
SHA-256 fingerprint of the synthesis inputs (the generated `.ys` script, every
source file's contents, and the `.vh`/`.svh`/`.h`/`.inc` headers in the include
directories and source directories) beside the netlist, verifies it before reusing,
and re-synthesizes on any mismatch — reporting `netlist_reused: False` with a
`netlist_reuse_skipped` reason. The fingerprint is content-based rather than
mtime-based because `resolve_sources` rewrites `code`/`files` sources into the
work_dir on every run, which would make an mtime check never reuse. References
to `$readmemh` or `$readmemb` force fresh synthesis so changes to external
initialization data reach the output. Include dependencies outside the
fingerprint also force fresh synthesis. Use `seeds` to control the sweep.

Vivado strategies include a `synth_design -directive`, which does change the
netlist, so there is nothing to reuse — which is also why the default attempt
count is lower there.

## Vivado strategies

Ordered cheapest-first, so stopping at the first one that closes is also the
fastest route to a result.

| Name | synth | place | route | phys_opt |
|---|---|---|---|---|
| `default` | — | — | — | no |
| `performance` | PerformanceOptimized | ExtraTimingOpt | Explore | yes |
| `explore` | PerformanceOptimized | Explore | AggressiveExplore | yes |
| `no_timing_relaxation` | AlternateRoutability | ExtraPostPlacementOpt | NoTimingRelaxation | yes |

Directive strings are interpolated into generated TCL, so they are allowlisted
in `vivado.py` (`SYNTH_DIRECTIVES`, `PLACE_DIRECTIVES`, `ROUTE_DIRECTIVES`)
rather than accepted as free text.

## `--timing-allow-fail` is load-bearing

Each attempt runs with `allow_timing_fail=True`. Without it nextpnr treats a
missed clock constraint as a hard error, and a near miss would return no fmax at
all — making the attempts incomparable and the whole sweep pointless. With it,
an attempt that routes but misses timing still reports its achieved fmax and
writes a bitstream.

This is why `success` and `closed` are separate:

- `success` — at least one attempt routed
- `closed` — a routed attempt met the target. `None` when no target was known,
  or when no routed attempt met it and at least one could not say either way
  (no derivable frequency, or a Vivado design with several clocks whose fmax
  straddle the target). The `summary` then says the verdict is unknown rather
  than reporting a miss. An attempt that logged a passing fmax but failed to
  route does not count, and does not stop the sweep.

A design that routes at 46 MHz against a 48 MHz target is `success: True,
closed: False`. The response still includes its output artifact. When
`requires_packing` is `true`, pack it before programming the device.

Every attempt writes the same output file in the shared `work_dir`, so the
sweep preserves the best attempt's output as `best.<ext>`. `bitstream_path`
points to that copy. The sweep stops with an error if the copy cannot be saved.

Vivado results carry `routed` with the same meaning as nextpnr's: routing
completed (`route_design completed successfully`), whether or not
`write_bitstream` then succeeded.

## Best-attempt selection

A routed attempt that meets the target takes priority. Nextpnr compares the
slowest clock's final reported frequency. Vivado reads each implemented
clock's period and setup slack from the timing summary's Clock Summary and
Intra Clock Table (`timing.clocks`, with a per-clock `max_freq_mhz`). One timed
clock gives the attempt's `max_freq_mhz`; with several, the target counts as met
when every clock reaches it, missed when none does, and unknown otherwise
(`meets_target: None`, explained in `timing.target_note`). It is also unknown
when a path the per-clock fmax does not cover fails: any negative setup slack
in the Inter Clock Table or Other Path Groups Table (listed in
`timing.failing_cross_paths`), or an overall setup WNS worse than every
clock's own WNS. The target is compared with the unrounded fmax. Summaries of
a multi-clock attempt list each clock's fmax. A single literal XDC
clock period is only a fallback for logs without those tables. Worst negative
slack ranks attempts that have no frequency, and negative hold slack is a timing
failure at any frequency.

## Budget guard

`max_attempts × timeout` must stay within `MAX_TOTAL_BUDGET_S` (3600). A sweep
that cannot finish inside an MCP client's patience is refused up front rather
than discovered by timing out. `timeout` is **per attempt** — the tool schema
says so explicitly, because the natural reading is otherwise.

## Early abort

A missing toolchain, bad input, a path-security rejection or a synthesis failure
will fail identically on every attempt, so the sweep stops at the first one
instead of burning the budget. `attempts_run` vs `attempts_planned` shows it
happened.

## Return shape

```python
{
  "success": True,
  "stage": "close_timing",
  "backend": "yosys",
  "closed": False,
  "target_mhz": 48.0,
  "achieved_mhz": 46.0,
  "margin_mhz": -2.0,
  "attempts_run": 4,
  "attempts_planned": 4,
  "attempts": [
    {"attempt": 1, "seed": 1, "routed": True, "max_freq_mhz": 44.12,
     "meets_target": False, "timing": {...}, "utilization": {...}},
    ...
  ],
  "best_attempt": 2,
  "best": {...},
  "bitstream_path": ".../best.asc",
  "requires_packing": true,
  "work_dir": "~/.fpgazero_mcp/work/timing/<hex>",
  "summary": "Did not close 48.0 MHz in 4 attempt(s); best was 46.0 MHz "
             "(range 44.12-46.0 MHz). Try more seeds, pipeline the critical "
             "path, or reduce the clock.",
}
```

Per-attempt records are deliberately compact — timing, utilization and the
label only. Full logs stay on the single `place_and_route` result for the best
attempt.

## Failure modes

| Condition | `error_code` |
|---|---|
| `backend="litex"`, seeds on Xilinx, strategies on nextpnr, unknown strategy, budget exceeded | `invalid_input` |
| no attempt routed | propagated from the best attempt (`pnr_failed`, `tool_not_found`, …) |
