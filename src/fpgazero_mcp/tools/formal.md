# formal.py — SymbiYosys formal verification

Exposes `sby` as a first-class tool. Simulation answers "does this design behave
for the stimulus I wrote?"; formal verification answers "does any reachable
state violate this property?" — which is the check an AI-driven flow can run
without having to invent good stimulus first.

## Entry point

```python
from fpgazero_mcp.tools.formal import formal_verify

formal_verify(
    code=...,            # or files={...} / project_dir="..."
    top_module="top",
    language="verilog",  # verilog | systemverilog | vhdl
    mode="bmc",          # bmc | prove | cover | live
    depth=20,
    engine="smtbmc",     # key of ENGINES
    multiclock=False,
    include_dirs=None,
    defines=None,
    timeout=300,
)
```

Source input uses the shared `tools/sources.py` resolver, so `code`, `files` and
`project_dir` (including `files.f` filelists) behave exactly as they do for
`synthesize`, `place_and_route` and `simulate`.

## Modes

| Mode | Question answered | Result meaning |
|---|---|---|
| `bmc` | Does any assertion fail within `depth` cycles? | PASS is **bounded** — no counterexample up to `depth` |
| `prove` | Does any assertion fail in any reachable state? | PASS sets `proved: true` — unbounded, by k-induction |
| `cover` | Is each `cover()` statement reachable? | PASS means all were reached within `depth` |
| `live` | Do liveness properties hold? | PASS sets `proved: true` — unbounded. Requires `engine="aiger-suprove"`; `depth` does not apply (sby rejects it) and is reported as `null` |

`bmc` is the default because it always terminates with a usable answer. `prove`
can return `UNKNOWN` when induction fails even though the property is true —
that usually means the design needs a strengthening invariant, and
`engine="abc-pdr"` is often dramatically faster for it.

## Why not `yosys_read_cmds`

The synthesis frontend discards `assert`/`assume`/`cover` cells and
`$anyconst`/`$anyseq`. Formal needs `read -formal`, so `_sby_script` builds its
own read commands rather than reusing the shared synthesis ones.

## Generated task file

```
[options]
mode bmc
depth 20

[engines]
smtbmc

[script]
read -formal design.v
prep -top top

[files]
design.v
```

sby stages `[files]` entries **by basename** into its own work directory, so
sources are copied flat into the workspace and a duplicate basename across the
design is rejected up front with `invalid_input`. So is a basename sby can't
list (whitespace, or a leading `#` or `[`), and a wildcard name such as
`core[0].v` that would also match another staged file (`core0.v`): Yosys
expands file names as glob patterns.

`engine` is a key into `ENGINES` rather than free text, because its value is
written verbatim into the generated task file.

## Return shape

```python
{
  "success": False,
  "tool": "sby",
  "status": "FAIL",           # PASS | FAIL | UNKNOWN | ERROR
  "mode": "bmc",
  "depth": 20,
  "engine": "smtbmc",
  "bounded": True,            # present for bmc/cover
  "engines": [{"engine": "smtbmc yices", "result": "FAIL"}],
  "failed_assertions": [{"module": "top", "location": "design.sv:14.7-14.32 (...)"}],
  "counterexample_trace": "~/.fpgazero_mcp/formal/<id>/engine_0/trace.vcd",
  "traces": ["~/.fpgazero_mcp/formal/<id>/engine_0/trace.vcd"],
  "error": "Property violated in 'top'. First failure: ...",
  "error_code": "formal_failed",
  "log": "...",
  "log_truncated": False,
}
```

A PASS in a bounded mode reports `proved: false` and says so in `summary`, so a
client does not mistake "no counterexample in 20 cycles" for a proof.

Trace files (`.vcd`, `.yw` witnesses, and, for a run that did not pass, the
`.aiw` witnesses the aiger engines write in `live` mode; empty files are
skipped) are copied out of the temporary workspace into
the data root (`<data root>/formal/<id>/`) before it is deleted, so
`counterexample_trace` and `traces` are absolute paths that stay valid.

SymbiYosys uses its own working directory, so include directories are passed
as absolute paths. Project filelists supply `+incdir+` and `+define+` options.
Explicit `defines` override matching filelist macros. Relative `include_dirs`
are resolved against `project_dir`, and for a project the root and every
source folder are added automatically.

Each source searches **its own folder first**, then the shared list (explicit
`include_dirs`, filelist `+incdir+`, the project root, the other source
folders). Without that, flattening would let a header in a shared include
directory shadow a same-named header beside the source that includes it.
Every listed file is compiled, in the listed order, including a header listed
in a filelist (`.vh`, `.svh`, `.h`, `.inc`), which may define macros later
files use. Such a header is staged in a subfolder of its own rather than next
to the sources, where Yosys would find it before any `-I` when another source
includes a same-named header; its original folder joins the end of the shared
list.

Sources are staged flat, and Yosys expands file names as glob patterns, so a
name like `core[^a].v` that would also match another staged source
(`coreb.v`) is refused. So is any path using a POSIX bracket expression
(`[[:digit:]]`), whose matches can't be checked.

A Yosys script can't hold an `-I` path with whitespace (or `;`, `#`, `"`):
Yosys splits on whitespace and keeps quotes in an option's value. Such a
directory is linked into the workspace under a plain name (a directory
junction on Windows, a symlink elsewhere) and passed relative to the folder
sby runs Yosys in. The links are removed, never followed, before the workspace
is deleted (VHDL needs none: GHDL takes no include directories). If no link can be made, the call fails with `invalid_input` before
sby runs: leaving the directory out could let a lower-priority header of the
same name change the verdict.

On `timeout` the whole process tree is terminated: sby starts its solvers in
separate process groups, which a plain subprocess timeout would leave running.

## Failure modes

| Condition | `error_code` |
|---|---|
| bad mode/engine/depth/top_module, no or duplicate sources | `invalid_input` |
| `sby` not on PATH | `tool_not_found` |
| exceeded `timeout` | `timeout` |
| FAIL, UNKNOWN, or sby task error | `formal_failed` |
