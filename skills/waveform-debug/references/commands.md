# wf.py command reference

All commands: `python3 wf.py <command> <file> [flags]`.
Global flags on every command: `--backend {auto,vcd,npi}`, `--no-cache`, `--text`.
Output is JSON on stdout unless `--text` is given. Errors print a JSON object
with `"error"` and exit non-zero.

## doctor

`wf doctor [--dump-api]`

Prints Python version, `VERDI_HOME`/`NOVAS_HOME`, and per-backend availability:

| field | meaning |
|---|---|
| `backends.vcd.available` | always true |
| `backends.npi.available` | pynpi importable, i.e. FSDB readable here |
| `backends.npi.fsdb2vcd` | path of the fallback converter, or null |
| `npi_api` | with `--dump-api`, the live pynpi surface (use this to adapt to a site-specific Verdi version) |

## info

`wf info <file>`

`signal_count`, `module_count`, `max_time_ps`, `max_time_ns`, `timescale`,
`source_format`, `backend`, `materialized_signals` (FSDB reads signals lazily),
`modules`. Quote `max_time_ns` and `timescale` before answering any timing
question.

## signals

`wf signals <file> [--match PATTERN] [--mode {auto,exact,suffix,contains,regex}] [--module SCOPE] [--limit N] [--keep-constants]`

Without `--match`, lists signals (optionally only inside `--module`). With
`--match`, ranks by relevance and drops constants/parameters unless
`--keep-constants`. Returns `{"count", "returned", "signals":[{"name","width"}]}`.

## value

`wf value <file> --signal NAME [NAME ...] [--at TIME ...] [--all] [--limit N]`

- Default: snapshot at each `--at` time (defaults to end of dump).
- `--all`: the full change list of each signal.
- Times accept `950ps`, `1.15ns`, `3.2us`, `-50ps`, or bare integers in ps.

Snapshot shape: `{"time_ps", "time_ns", "signals": {"<name>": {"bin","hex","dec","value"}}}`.
An unknown name yields `{"error": "signal '...' not found"}` inside that entry
instead of failing the whole call.

## watch

`wf watch <file> --signal NAME [NAME ...] [--trigger NAME] [--window START END] [--trigger-on {first,any}] [--max N]`

Three modes:

1. `--trigger sig` — one event per rising edge of `sig`, other signals sampled there.
2. no trigger, `--trigger-on first` (default) — events at changes of the first listed signal.
3. no trigger, `--trigger-on any` — events at changes of any listed signal.

`--window` restricts to an absolute time range (also accepts `100ns-300ns`).
Returns `{"count", "events":[{"time_ps","time_ns","signals":{...},"triggered_by"}]}`
where `count` is the number of returned events and `triggered_by` names the
signal that caused that event.

## edges

`wf edges <file> --signal NAME [--edge {both,rising,falling}] [--from TIME] [--to TIME] [--window START END] [--scan N] [--limit N]`

`--scan` caps how many changes are examined (default generous). Returns
`{"signal", "count", "edges":[{"time_ps","time_ns","from","to","edge"}]}`.

## transactions

`wf transactions <file> --valid SIG [--ready SIG] [--data SIG ...] [--max N] [--burst]`

One transaction per `valid` rise; end is the handshake instant when `--ready` is
given, otherwise the fall of `valid`. Each entry carries `start_time_ps`,
`end_time_ps`, `duration_ns`, `data` (values captured at completion) and
`complete`.

`--burst` adds:

- `bursts` — beats folded per `wlast`/`last`, with `beat_count`, `bytes`, `start_time_ps`
- `stats` — `count`, `complete_count`, `duration_{min,avg,max}_ns`, `gap_*_ns`,
  `total_time_ns`

## axi

`wf axi <file> [--channel {write,read,all}] [--prefix PREFIX] [--max N]`

Write channel correlates AW → W beats → B and reports per-phase latency
(`aw_to_first_w_ns`, `w_to_b_ns`, `total_ns`); read channel correlates AR → R
beats. `--prefix w` analyses a single channel by signal prefix instead.

## protocol

`wf protocol <file> [--channel {write,read}] [--valid SIG --ready SIG] [--limit N]`

With `--valid`+`--ready`, checks a plain handshake (valid dropped before ready,
stable data during stall). Otherwise applies AXI channel rules and reports
violations with `time_ps`, `rule`, and a message.

## clock

`wf clock <file> [--signal NAME]`

`period_ns`, `frequency_mhz`, `duty_cycle_pct`, `jitter_ns`, edge counts, and
`gated_periods` (gaps longer than 1.5 periods, i.e. clock gating or a stall).
Omit `--signal` to auto-detect the fastest-toggling clock-like signal.

## activity

`wf activity <file> [--module SCOPE] [--top N]`

`total_signals`, `total_changes`, `avg_changes_per_signal`, the busiest signals,
and `dead_signals` (never changed — candidates for dead logic or unconnected
ports). Constants and parameters appear here; that is expected.

## ascii

`wf ascii <file> --signal NAME [NAME ...] [--from TIME] [--to TIME] [--width N]`

Returns `{"from_ns","to_ns","drawing"}`. The drawing is plain text with a time
axis whose first and last tick are the window bounds; paste it into an answer
as-is.

## diff

`wf diff <file> [--other FILE] [--signal NAME ...] [--from TIME --to TIME] [--limit N]`

- With `--other`: compares two dumps signal by signal and reports the first
  divergence per signal (`first_divergence` gives time and both values).
- Without `--other`: time diff inside one dump — which signals changed between
  `--from` and `--to`.

## Exit codes

| code | meaning |
|---|---|
| 0 | answered |
| 1 | runtime failure (file missing, parse error, backend unavailable) |
| 2 | bad arguments (argparse, unknown time format, missing required flag) |
