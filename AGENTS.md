# waveform-debug — project rules for agents

Read this before touching the code. The shape of the project changed in v2.0:
the deliverable is a **Skill plus a zero-install CLI**, and MCP is an optional
wrapper on top. Anything that describes "32 MCP tools" is stale.

Repository: https://github.com/schalkiii/waveform-mcp

## What runs where

```
python3 wf.py <command> <file> [flags]      # the only interface agents use
python3 src/waveform_mcp/server.py          # optional MCP front end (stdio)
ln -s bin/wf ~/bin/wf                       # optional shortcut
```

Tests (each file inserts `src/` on its own, no PYTHONPATH needed):

```
python3 tests/test_core.py             # parsing and queries
python3 tests/test_backends.py         # npi adapter vs vcd backend (fake pynpi)
python3 tests/test_protocol_checks.py  # protocol rules: true and false positives
python3 tests/test_e2e.py [--real]     # CLI end to end, optional 22MB dump
python3 tests/test_server.py           # MCP stdio, 15 tools
python3 tests/test_real_vcd.py <dump>  # performance and correctness on a real file
```

## Layout

```
wf.py                  zero-install entry point
bin/wf                 sh launcher that resolves its own symlink
src/waveform_mcp/
  core.py              WaveformSession — all query logic, no I/O policy
  model.py             SignalStore — lazy signal materialisation for FSDB
  backends/vcd.py      VCD parser (stdlib) + fsdb2vcd fallback
  backends/npi.py      pynpi adapter, every NPI call lives here
  cli.py               13 subcommands, JSON by default
  server.py            optional MCP wrapper, 15 tools, thin over the CLI layer
skills/waveform-debug/ SKILL.md + references/commands.md
tests/                 five suites plus a fake pynpi package
docs/DESIGN.md         design and roadmap
```

## Conventions that must not regress

- **Time is picoseconds everywhere internally.** Inputs accept `int` (ps) or
  strings (`3200ps`, `1.15ns`, `3.2us`, `-50ps`). Outputs carry both `*_ps` and
  `*_ns`; the ns value is what a human reads.
- **Unknown change counts are `None`, never 0.** FSDB signals are lazy, so
  `len()` is not known until a signal is read; treating it as 0 silently
  classified live signals as constants.
- **Every backend must answer identically.** `test_backends.py` feeds the same
  VCD through the fake NPI adapter and the VCD parser and compares snapshots,
  edges, transactions and clock stats. A change to one backend needs the other
  to agree.
- **Never round a timestamp before scaling.** NPI reports seconds-in-dump-unit
  as floats (`0.4` ns); `int()` before multiplying by the unit scale was the
  source of the "everything collapses to t=0" bug. Round only after scaling.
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
- **One transaction per valid rise.** Back-to-back AXI beats that hold VALID
  high need `--burst` folding, which groups by the `last` beat.
- Code comments in English, user-facing docs in Chinese.

## Tool surface

CLI subcommands (13): `doctor`, `info`, `signals`, `value`, `watch`, `edges`,
`transactions`, `axi`, `protocol`, `clock`, `activity`, `ascii`, `diff`.

MCP tools (15): `load_waveform`, `close_session`, `check_environment`,
`waveform_info`, `list_signals`, `read_values`, `watch_signals`, `find_edges`,
`find_transactions`, `analyze_axi`, `check_protocol`, `analyze_clock`,
`signal_activity`, `render_ascii_wave`, `diff_waveforms`.

Adding a capability means: one `WaveformSession` method, one subcommand, one
MCP tool, one line in `references/commands.md`, and a test.

## Current state (v2.0)

- Two backends: FSDB through Verdi NPI (lazy, no fsdb2vcd round trip) and VCD
  through a pure-stdlib parser (Windows / no-Verdi fallback).
- CLI + Skill is the delivery; MCP optional.
- Verified on a synthetic 8-signal VCD and the 22MB `axi2mem_tb.vcd`
  (671 signals, 1.67M changes, 475us, 100MHz clock).
- The real dump went from 15489 protocol "violations" to 0 after the two
  false-positive fixes; the synthetic cases prove real violations are still
  caught.
- Unverified on a real Verdi machine: the NPI adapter has only run against the
  fake package. First run on site should be `wf.py doctor --dump-api` and then
  `test_backends.py` with a real `.fsdb`.

## Roadmap

- v2.1: FSDB open cost measured on site; if a single `wf.py` call pays a large
  NPI open cost, add a small resident daemon behind the same CLI.
- v2.2: FSM state extraction, transaction export to CSV/JSON, time bookmarks.
- Not planned: a GUI viewer, X-propagation tracing — use Verdi for those.
