#!/usr/bin/env python3
"""End-to-end test of the CLI the Skill tells an agent to run.

This walks the same path a debugging agent takes: find the environment, list
signals, read a value, follow a transaction, draw a window, compare a waveform
with itself. Every call goes through wf.py, so it also proves the zero-install
entry point works without pip install.

Usage:
  python tests/test_e2e.py            # synthetic VCD
  python tests/test_e2e.py --real     # also the 22 MB axi2mem VCD if present
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WF = os.path.join(ROOT, "skills", "waveform-debug", "scripts", "wf.py")
SYNTH = os.path.join(HERE, "test_waveform.vcd")
REAL = r"D:\workspace\axi2mem\sim\axi2mem_tb.vcd"

failures = []


def run(*args):
    """Run one wf.py subcommand and return its parsed JSON."""
    proc = subprocess.run([sys.executable, WF, *args],
                          capture_output=True, text=True, cwd=ROOT)
    if proc.returncode != 0:
        raise RuntimeError(f"wf.py {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    body = proc.stdout.strip()
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(f"wf.py {' '.join(args)} did not print JSON:\n{body}\n{proc.stderr}")


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok else f"  {detail}"))
    if not ok:
        failures.append(f"{label} {detail}")


def main():
    print("=" * 60)
    print(f"CLI end-to-end on {os.path.basename(SYNTH)}")
    print("=" * 60)

    print("\n=== 1. doctor: which readers exist here")
    doc = run("doctor")
    check("doctor reports vcd backend", "vcd" in doc["backends"])

    print("\n=== 2. info")
    info = run("info", SYNTH)
    check("8 signals, 1150 ps end",
          info["signal_count"] == 8 and info["max_time_ps"] == 1150, info)

    print("\n=== 3. signals (search)")
    found = run("signals", SYNTH, "--match", "valid")
    names = [row["name"] for row in found["signals"]]
    check("search finds the two valid signals", len(names) >= 2, names)

    print("\n=== 4. value at a time, and whole change list")
    snap = run("value", SYNTH, "--signal", "result", "--at", "450ps")["snapshots"][0]
    check("result is 0xFA at 450ps",
          snap["signals"]["tb.dut.result"]["hex"] == "0x0000000FA", snap)
    chg = run("value", SYNTH, "--signal", "result", "--all")
    times = [c["time_ps"] for c in chg["signals"][0]["changes"]]
    check("three changes at 0/400/800ps", times == [0, 400, 800], times)

    print("\n=== 5. edges")
    edges = run("edges", SYNTH, "--signal", "clk", "--edge", "rising")
    check("10 rising edges over 0-1.15ns", edges["count"] == 10, edges["count"])

    print("\n=== 6. transactions, with burst folding and stats")
    tx = run("transactions", SYNTH, "--valid", "valid_out", "--data", "result",
             "--ready", "ready_in", "--burst")
    check("2 transactions", tx["count"] == 2, tx["count"])
    check("stats carry a gap", tx["stats"]["gap_avg_ns"] > 0, tx["stats"])

    print("\n=== 7. watch: several signals in one window")
    w = run("watch", SYNTH, "--signal", "valid_out", "result", "--window", "300ps", "700ps",
            "--trigger-on", "any")
    check("watch count matches events", w["count"] == len(w["events"]) > 0, w["count"])

    print("\n=== 8. clock")
    clk = run("clock", SYNTH, "--signal", "clk")
    check("period is 100 ps", abs(clk.get("period_ns", 0) - 0.1) < 1e-9, clk)

    print("\n=== 9. ascii sketch")
    art = run("ascii", SYNTH, "--signal", "clk", "valid_out", "--from", "300ps", "--to", "600ps")["drawing"]
    check("sketch shows both signals",
          "clk" in art and "valid_out" in art and "\n" in art.strip())

    print("\n=== 10. diff a waveform against itself")
    d = run("diff", SYNTH, "--other", SYNTH)
    check("no divergences against itself", d["divergences"] == 0, d)

    print("\n=== 11. time diff inside one waveform")
    td = run("diff", SYNTH, "--from", "400ps", "--to", "800ps", "--signal", "result")
    check("result changed between 400 and 800ps", len(td["changes"]) >= 1, td)

    print("\n=== 12. unknown signal gives a clear message, not a traceback")
    bad = subprocess.run([sys.executable, WF, "value", SYNTH, "no_such_signal"],
                         capture_output=True, text=True, cwd=ROOT)
    check("non-zero exit or explicit error",
          bad.returncode != 0 or "not found" in bad.stdout,
          (bad.returncode, bad.stdout[:120], bad.stderr[:120]))
    check("no raw traceback", "Traceback" not in bad.stderr, bad.stderr[:200])

    if "--real" in sys.argv and os.path.exists(REAL):
        print("\n" + "=" * 60)
        print(f"Real waveform smoke test: {os.path.basename(REAL)}")
        print("=" * 60)
        rinfo = run("info", REAL)
        check("671 signals parsed", rinfo["signal_count"] > 600, rinfo["signal_count"])
        rclk = run("clock", REAL, "--signal", "clk")
        check("100 MHz clock", abs(rclk.get("frequency_mhz", 0) - 100) < 1, rclk)
        raxi = run("axi", REAL, "--channel", "write", "--max", "3")
        check("AXI write analysis returns a payload", bool(raxi.get("write")),
              list(raxi.get("write", {}))[:6])

    print("\n" + "=" * 60)
    if failures:
        print(f"FAILED: {len(failures)}")
        for f in failures:
            print("  -", f)
        return 1
    print("ALL CLI E2E TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
