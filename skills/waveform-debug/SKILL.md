---
name: waveform-debug
description: Use when a simulation dump (FSDB/VCD) has to answer a question — where a signal first goes X, which beats a valid-ready or AXI burst actually moved, why the read data is wrong at 3.2us, or whether two dumps diverge — and opening Verdi is slower than asking the dump directly. Also use before writing pynpi scripts for routine value/edge/transaction lookups.
---

# Waveform Debug (wf.py)

## Overview

`wf.py` answers questions about a dump instead of dumping values. It reads VCD
with the Python standard library and FSDB through Verdi NPI (`pynpi`) when Verdi
is installed, so it works on a locked-down machine with no pip install and no
license checkout beyond what the shell already has.

Core principle: **ask the dump protocol-level questions.** "Show me wdata every
cycle for 4us" is a table you then have to read. "Which AXI write beats had wvalid
without wready, and what was awaddr" is an answer.

## When to Use

Use when:

- A testbench check failed and you need the dump's version of events
- An AXI or valid-ready handshake must be reconciled beat by beat
- A signal is X/unknown at some time and you need the first moment it went X
- Two dumps (golden vs failing, pre/post fix) must be compared
- You need clock period/duty/gating, or a list of signals that never toggled

Do not use when:

- You need visual waveform navigation, cursors, or bus decoding → use Verdi
- You need X-source tracing through the design hierarchy with Verdi's own
  database semantics → use `pynpi` directly or the Verdi GUI
- The design is not simulated yet — no dump, no answer

## Quick Reference

Run through the interpreter so no executable bit or PATH is needed. `wf` below
means `python3 <checkout>/wf.py` (or `./bin/wf` when the symlink is installed).

| Question | Command |
|---|---|
| Which readers work here? | `wf doctor` |
| Size, time range, timescale | `wf info dump.fsdb` |
| Find a signal by short name | `wf signals dump.fsdb --match wdata` |
| Value at one or more times | `wf value dump.fsdb --signal wdata awaddr --at 3.2us` |
| Every change of a signal | `wf value dump.fsdb --signal state --all` |
| Several signals around a window | `wf watch dump.fsdb --signal wvalid wready wdata --window 3.0us 3.4us` |
| Rising/falling edges | `wf edges dump.fsdb --signal wclk --edge rising` |
| valid-ready beats (+ burst folding) | `wf transactions dump.fsdb --valid wvalid --ready wready --data wdata --burst` |
| AXI AW+W+B / AR+R correlation | `wf axi dump.fsdb --channel write` |
| Protocol violations | `wf protocol dump.fsdb --channel write` |
| Clock period, frequency, gating | `wf clock dump.fsdb --signal clk` |
| Activity ranking, dead signals | `wf activity dump.fsdb --top 20` |
| ASCII sketch for a chat reply | `wf ascii dump.fsdb --signal clk wvalid --from 3.0us --to 3.4us` |
| Two dumps / two times compared | `wf diff dump.fsdb --other golden.fsdb` |

Add `--text` for a human table instead of JSON, `--no-cache` to bypass the VCD
pickle cache, `--backend vcd|npi` to force a reader.

## Workflow

1. `wf doctor` — confirm whether FSDB is readable here. If `npi.available` is
   false, either the dump is VCD or Verdi is not on this machine; ask for a VCD
   rather than guessing.
2. `wf info` — note `signal_count`, `max_time_ns` and `timescale` before quoting
   any time. Times in answers must be in the dump's units.
3. `wf signals --match <fragment>` — find the real hierarchical name; every other
   command accepts the short name once it is unambiguous.
4. Move from cheap to expensive: `value` → `watch`/`edges` → `transactions`/`axi`
   → `protocol`. Each step should shrink the time window before the next.
5. When the answer is a picture, use `ascii`; when it is a table, use `--text`.

## Common Mistakes

- **Reading `watch` output as "anything changed".** With `--trigger-on first`
  (the default) only the first listed signal starts an event; the rest are just
  captured at that instant. Use `--trigger-on any`, or pass `--trigger` for a
  rising-edge anchor.
- **Assuming one transaction per burst.** `transactions` counts beats, i.e. one
  per `valid` rise. Pass `--burst` to fold beats into bursts and get length,
  byte count, gaps and throughput.
- **Bare numbers as picoseconds.** `--at 3200` means 3200 ps, not 3.2 us. Write
  `3.2us`, `3200ns`, or `3200ps` explicitly.
- **Blaming the DUT for X at t=0.** Signals that are X before reset are normal;
  check the first change of the signal, not the initial value.
- **Quoting `count` from a truncated list.** `--limit` cuts the returned rows;
  the payload's count is the filtered total only where documented — read
  `count` and `returned` together.

## Reference

- `references/commands.md` — every flag, output field, and error code
- `README.md` in the checkout — deployment and MCP setup
