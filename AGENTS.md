# waveform-debug — project rules for agents

Read this before touching the code. The deliverable is **one Skill folder that
carries its own code**. There is no MCP front end any more; anything that
describes "32 tools", "15 MCP tools" or `server.py` is stale.

Repository: https://github.com/schalkiii/waveform-mcp

## What runs where

```
python3 skills/waveform-debug/scripts/wf.py <command> <file> [flags]   # the interface
python3 wf.py <command> <file> [flags]                                  # same thing, repo root shim
```

The package sits inside the skill (`skills/waveform-debug/scripts/waveform_debug/`),
so copying `skills/waveform-debug/` to another machine is enough to run it. Do not
move code back out to a top-level `src/`.

Tests (each file inserts the scripts dir on its own, no PYTHONPATH needed):

```
python3 tests/test_core.py             # parsing and queries
python3 tests/test_backends.py         # npi adapter vs vcd backend (fake pynpi, 15 checks)
python3 tests/test_protocol_checks.py  # protocol rules: true and false positives
python3 tests/test_analysis.py         # X regions, FSM sequence, handshake waits
python3 tests/test_e2e.py [--real]     # CLI end to end, optional 22MB dump
python3 tests/test_real_vcd.py <dump>  # correctness and timing on a real file
python3 tests/bench.py [<dump>]        # performance baseline (medians per operation)
```

## Layout

```
wf.py                     repo-root shim (sys.path + runpy forward)
skills/waveform-debug/
  SKILL.md                 when to use which command, method, common mistakes
  references/              methodology.md, commands.md
  scripts/wf.py            self-contained entry point
  scripts/waveform_debug/
    core.py                WaveformSession — all query logic, no I/O policy
    analysis.py            design-agnostic views: X, state sequence, stalls, bursts
    store.py               SignalChanges — parallel arrays per signal
    model.py               SignalStore — lazy signal materialisation for FSDB
    backends/vcd.py        VCD parser (stdlib) + fsdb2vcd fallback
    backends/npi.py        pynpi adapter, every NPI call lives here
    cli.py                 15 subcommands, JSON by default
tests/                     six suites, a fake pynpi package, bench.py
docs/DESIGN.md             design and measured numbers
```

## Conventions that must not regress

- **Time is picoseconds everywhere internally.** Inputs accept `int` (ps) or
  strings (`3200ps`, `1.15ns`, `3.2us`, `-50ps`). Outputs carry both `*_ps` and
  `*_ns`; the ns value is what a human reads.
- **Never round a timestamp before scaling.** NPI reports seconds-in-dump-unit
  as floats (`0.4` ns); `int()` before multiplying by the unit scale was the
  source of the "everything collapses to t=0" bug. Round only after scaling.
  Query windows use float division for the same reason.
- **Unknown change counts are `None`, never 0.** FSDB signals are lazy, so
  `len()` is not known until a signal is read; treating it as 0 silently
  classified live signals as constants.
- **`vcd.signals[name]` is a `SignalChanges`, not a list.** It answers `len()`,
  indexing, slicing, iteration and `bisect`, and builds `SignalChange` objects
  only when read. Whole-dump scans must go through `times`, `distinct_values()`,
  `has_unknown()` or `value_at_or_before()` instead of materialising objects —
  that is where the 15x on `x --all` came from.
- **Bump `CACHE_SCHEMA_VERSION` in `core.py` whenever the stored layout changes**
  (new field, new type, new pickled shape). Old caches are then invalidated
  automatically; there is no migration path and none is wanted.
- **Every backend must answer identically.** `test_backends.py` feeds the same
  VCD through the fake NPI adapter and the VCD parser and compares snapshots,
  edges, transactions and clock stats. A change to one backend needs the other
  to agree.
- **`analysis.py` stays protocol-agnostic.** No signal naming conventions, no
  AXI assumptions. Anything that needs to know "wlast" or "awvalid" belongs in
  `core.py` behind the `axi` / `protocol` commands.
- **Failures are data, not tracebacks.** The CLI catches `FileNotFoundError`,
  `KeyError`, `ValueError`, `RuntimeError` and prints one JSON error line to
  stderr with exit code 2. Never let a stack trace reach the agent.
- **Protocol checks must be provable both ways.** Every rule needs a case that
  trips it and a case that must stay silent (`test_protocol_checks.py`). The
  false-positive history: data changes at the same timestamp as VALID rising
  belong to the new beat, and pairing the i-th B response with the i-th WLAST
  invents violations on interleaved bursts.
- **Transaction data is keyed by the caller's signal names** (`wlast`,
  `wdata[31:0]`), not by a normalised field name. Look fields up by leaf-name
  suffix.
- **One transaction per request rise.** Back-to-back beats that hold the request
  high need `--burst` folding, which groups by the last beat.
- Code comments in English, user-facing docs in Chinese, plain language, no
  invented abbreviations.

## Tool surface

15 subcommands: `doctor`, `info`, `signals`, `value`, `watch`, `edges`,
`transactions`, `x`, `fsm`, `axi`, `protocol`, `clock`, `activity`, `ascii`,
`diff`.

Adding a capability means: one `WaveformSession` method (or an `analysis.py`
function when it is design-agnostic), one subcommand, one line in
`references/commands.md`, and a test.

## Current state (v3.0)

- One delivery: the skill folder, code included. No MCP server, no `mcp`
  dependency, no session-management commands.
- Two backends: FSDB through Verdi NPI (lazy, no fsdb2vcd round trip) and VCD
  through a pure-stdlib parser (Windows / no-Verdi fallback).
- Columnar per-signal storage: 22.41MB dump parses in 1.2s, reopens from cache
  in 0.07s, keeps 53MB resident, `x --all` runs in 0.2s.
- Verified on a synthetic 8-signal VCD and the 22MB `axi2mem_tb.vcd`
  (671 signals, 1.67M changes, 475us, 100MHz clock).
- The real dump went from 15489 protocol "violations" to 0 after the two
  false-positive fixes; the synthetic cases prove real violations are still
  caught.
- Unverified on a real Verdi machine: the NPI adapter has only run against the
  fake package. First run on site should be `wf.py doctor --dump-api` and then
  `test_backends.py` with a real `.fsdb`.

## Roadmap

- v3.1: FSM state-name mapping from an optional state table, transaction export
  to CSV/JSON, time bookmarks.
- v3.2: FSDB open cost measured on site; if a single call pays a large NPI open
  cost, add a small resident daemon behind the same CLI.
- Not planned: a GUI viewer, X-propagation tracing — use Verdi for those.
