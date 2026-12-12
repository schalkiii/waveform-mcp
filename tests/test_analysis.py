#!/usr/bin/env python3
"""Generic analysis: X regions, X scan, FSM sequence, handshake stalls.

These views must work on any design, so the fixtures below are deliberately
protocol-free: a bus that goes X and recovers, a 3-bit state register, and a
request/acknowledge pair with one stall.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "skills", "waveform-debug", "scripts"))

from waveform_debug.core import WaveformSession  # noqa: E402
from waveform_debug import analysis  # noqa: E402

VCD = """$date today $end
$timescale 1ns $end
$scope module tb $end
$var wire 8 ! data $end
$var wire 3 " state $end
$var wire 1 # req $end
$var wire 1 $ ack $end
$upscope $end
$enddefinitions $end
#0
bxxxxxxxx !
bxxx "
0#
0$
#10
b00000000 !
b000 "
#20
1#
b001 "
#40
1$
#50
0#
0$
b00000010 !
b010 "
#70
1#
#90
1$
b00000100 !
#95
0#
0$
#100
b10zzzzzz !
#110
b11111111 !
"""

failures = []


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok else f"  {detail}"))
    if not ok:
        failures.append(label)


def main():
    path = os.path.join(tempfile.mkdtemp(prefix="wf_analysis_"), "gen.vcd")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(VCD)

    session = WaveformSession(path, use_cache=False)
    try:
        print("=== X regions on one signal")
        regions = analysis.x_regions(session, "data")
        summary = [(r["start_time_ns"], r["end_time_ns"], r["resolved_to"]) for r in regions]
        print(f"  {summary}")
        check("two X regions", len(regions) == 2, regions)
        check("first one resolves at 10ns", regions[0]["end_time_ns"] == 10.0, regions[0])
        check("second one is partial-width X", regions[1]["value_at_start"] == "10zzzzzz",
              regions[1]["value_at_start"])

        print("\n=== X scan across the dump")
        scan = analysis.x_scan(session)
        names = [h["signal"] for h in scan["hits"]]
        print(f"  {scan['signals_with_x']} of {scan['scanned_signals']}: {names}")
        check("data and state both had X", set(names) == {"tb.data", "tb.state"}, names)
        check("sorted by first appearance",
              scan["hits"][0]["first_time_ps"] <= scan["hits"][-1]["first_time_ps"])

        print("\n=== FSM sequence")
        seq = analysis.fsm_sequence(session, "state")
        states = [s["state"] for s in seq["sequence"]]
        print(f"  states={states} dwell={[s['dwell_ns'] for s in seq['sequence']]}")
        check("X skipped by default", "x" not in states, states)
        check("three real states", states == ["0", "1", "2"], states)
        check("dwell runs from entry to the next change",
              seq["sequence"][0]["dwell_ns"] == 10.0, seq["sequence"][0])

        seq_x = analysis.fsm_sequence(session, "state", ignore=[])
        check("ignore='' keeps the X state", seq_x["sequence"][0]["state"] == "x",
              seq_x["sequence"][0])

        print("\n=== Handshake beats and stalls")
        hs = analysis.handshake_beats(session, "req", "ack")
        print(f"  beats={hs['beats']} stalls={hs['stall_count']} {hs['stalls']}")
        check("two beats", hs["beats"] == 2, hs["beats"])
        check("waits end when ack rises, not when req drops",
              hs["stall_count"] == 2 and hs["stalls"][0]["wait_ns"] == 20.0,
              hs["stalls"])
    finally:
        session.unload()
        os.unlink(path)

    print("\n" + "=" * 60)
    if failures:
        print(f"FAILED: {len(failures)}")
        return 1
    print("ALL ANALYSIS TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
