---
name: waveform-debug
description: Use when a simulation dump (FSDB/VCD) has to answer a question about any design — why a check failed, where a signal went X, what sequence a state register walked, whether a handshake stalled, whether two dumps diverge — instead of opening a waveform viewer. Triggers include FSDB, VCD, Verdi, pynpi, tb dump, waveform, 看一下波形, X 传播, 卡在 valid, 状态机跳错.
---

# Waveform Debug

## Overview

`wf.py` answers questions about a dump. VCD is read with the Python standard
library, FSDB through Verdi NPI (`pynpi`) when Verdi is installed, so it runs on
a locked-down machine with no install step.

Core principle: **each call must shrink the search space.** A dump has millions
of transitions; a useful answer is a time, a signal and a reason — not a table
you still have to read.

## When to Use

- A testbench check failed and you need the dump's version of events
- A signal is X/Z somewhere and you need the interval and the exit point
- A handshake (ready/valid, req/ack, any pair) looks stuck or slow
- A state register takes an unexpected path
- Two dumps (golden vs failing) must be compared
- Clock period, duty, gating, or "which signals never toggle"

Do not use when:

- You need visual navigation, cursors, or bus decoding → Verdi
- You need X-source tracing through the hierarchy with Verdi's own database
  semantics → `pynpi` directly or the GUI
- No dump exists yet

## The method

Work down this ladder; stop as soon as the question is answered.

1. **Frame the question as a signal and a time.** "Read data is wrong at 3.2us"
   → which signal, which clock edge, which beat.
2. **Confirm the toolchain before trusting output.** `python3 <skill>/scripts/wf.py doctor`.
   If `npi.available` is false you are looking at a VCD, or at a machine without
   Verdi — say so instead of guessing.
3. **Locate the signal.** `signals --match <fragment>`; later commands accept the
   short name once it resolves to a single path.
4. **Narrow time before widening signals.** `value --at` → `watch --window` →
   only then `transactions` / `fsm` / `x`.
5. **Classify the failure before explaining it.** Wrong value, missing beat,
   extra beat, stall, X, or divergence — each has its own next command (see
   `references/methodology.md`).
6. **Quote evidence, not impressions.** Report `time_ns`, the full signal path,
   and the values on both sides of the change.

## Quick Reference

`wf` below is `python3 <skill>/scripts/wf.py`. Add `--text` for a human table.

| Question | Command |
|---|---|
| Which readers work here? | `wf doctor` |
| Size, time range, timescale | `wf info dump.fsdb` |
| Find a signal by fragment | `wf signals dump.fsdb --match wdata` |
| Values at one or more times | `wf value dump.fsdb --signal wdata state --at 3.2us` |
| Every change of a signal | `wf value dump.fsdb --signal state --all` |
| Several signals in a window | `wf watch dump.fsdb --signal a b c --window 3.0us 3.4us` |
| Edges | `wf edges dump.fsdb --signal clk --edge rising` |
| Ready/valid beats | `wf transactions dump.fsdb --req valid --ack ready --data dout` |
| Beats folded into bursts | `wf transactions ... --burst` |
| X/Z intervals | `wf x dump.fsdb --signal wdata` |
| X anywhere in the dump | `wf x dump.fsdb --all` |
| State sequence | `wf fsm dump.fsdb --signal ctrl_state` |
| AXI phase latency | `wf axi dump.fsdb --channel write` |
| Protocol rules | `wf protocol dump.fsdb --channel write` |
| Clock stats | `wf clock dump.fsdb --signal clk` |
| Activity / dead signals | `wf activity dump.fsdb --top 20` |
| Sketch for a chat reply | `wf ascii dump.fsdb --signal clk valid --from 3.0us --to 3.4us` |
| Two dumps compared | `wf diff dump.fsdb --other golden.fsdb` |

## Common Mistakes

- **Bare numbers are picoseconds.** `--at 3200` is 3200 ps. Write `3.2us`.
- **`watch` defaults to the first signal as trigger.** The other listed signals
  are only sampled at that instant. Pass `--trigger-on any` or `--trigger <sig>`.
- **One transaction per valid rise.** A burst holding valid high counts as one
  entry; `--burst` splits it into beats.
- **X at time 0 is usually reset, not a bug.** Check when it resolves, or use
  `x --all` and sort by first appearance.
- **`fsm` skips X by default,** so a register stuck at X looks empty. Pass
  `--ignore ''` to see it.
- **Do not quote a truncated list as a total.** Read `count` and the returned
  rows separately.

## Reference

- `references/methodology.md` — failure type → command table, worked examples for
  value bugs, hangs, X, FSM and diff
- `references/commands.md` — every flag and output field
- `scripts/wf.py` — the tool; copy the whole `waveform-debug` folder and it runs

One practical note on cost: the first open of a dump parses it (about a second
per 20MB of VCD), and every later open reuses `.waveform_cache/` next to the
dump and takes about a tenth of a second. So asking several questions about the
same dump is cheap — do not avoid a second query to "save time". If you
re-simulated the dump, the cache keys on mtime and size, so it re-parses by
itself; `--no-cache` forces a fresh read.
