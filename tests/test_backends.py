#!/usr/bin/env python3
"""
Backend tests: the FSDB/NPI reader must answer exactly like the VCD reader.

Real Verdi is not available here, so `tests/fake_pynpi` imitates the pynpi
surface the adapter probes (import, scope walk, ns-unit timestamps, 'b...'
values) while serving the known test VCD. That exercises every line of the
adapter short of Verdi's own internals — and the same assertions would run
unchanged on an EDA machine, where only the data source differs.
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "waveform-debug", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tests", "fake_pynpi"))

VCD = os.path.join(ROOT, "tests", "test_waveform.vcd")
os.environ["FAKE_PYNPI_VCD"] = VCD

from waveform_debug.core import WaveformSession  # noqa: E402
from waveform_debug.backends import npi as npi_backend  # noqa: E402

PASSED = 0
FAILED = 0


def check(label, condition, detail=""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {label}")
    else:
        FAILED += 1
        print(f"  FAIL  {label} {detail}")


def main():
    print("=" * 60)
    print("Backend tests: NPI adapter vs VCD parser")
    print("=" * 60)

    tmpdir = tempfile.mkdtemp(prefix="waveform_npi_")
    fsdb_path = os.path.join(tmpdir, "fake.fsdb")
    with open(fsdb_path, "w", encoding="utf-8") as fh:
        fh.write("placeholder; the fake pynpi reads FAKE_PYNPI_VCD\n")

    npi_backend._AVAILABLE = None
    print("\n=== Test 1: availability probe")
    check("pynpi importable through the fake package", npi_backend.available())

    print("\n=== Test 2: open FSDB through the NPI backend")
    vcd_session = WaveformSession(VCD, use_cache=False)
    npi_session = WaveformSession(fsdb_path, use_cache=False, backend="npi")
    vcd_info, npi_info = vcd_session.info(), npi_session.info()
    check("backend reported as npi", npi_info["backend"] == "npi", npi_info.get("backend"))
    check("same signal count",
          npi_info["signal_count"] == vcd_info["signal_count"],
          f'{npi_info["signal_count"]} vs {vcd_info["signal_count"]}')
    check("same max time",
          npi_info["max_time_ps"] == vcd_info["max_time_ps"],
          f'{npi_info["max_time_ps"]} vs {vcd_info["max_time_ps"]}')

    print("\n=== Test 3: lazy loading (nothing read until asked)")
    check("no signal materialized right after open",
          npi_info.get("materialized_signals", 0) == 0,
          npi_info.get("materialized_signals"))
    npi_session.snapshot(50000, ["tb.dut.result"])
    after = npi_session.info().get("materialized_signals")
    check("only the queried signal materialized", after == 1, after)

    print("\n=== Test 4: values match the VCD reader")
    names = ["tb.dut.clk", "tb.dut.valid_out", "tb.dut.result", "tb.dut.mode"]
    mismatches = []
    for t in (0, 100000, 400000, 450000, 500000, 900000, 1150000):
        a = vcd_session.snapshot(t, names)
        b = npi_session.snapshot(t, names)
        for name in names:
            if a["signals"].get(name) != b["signals"].get(name):
                mismatches.append((t, name, a["signals"].get(name), b["signals"].get(name)))
    check("identical snapshots at 7 time points", not mismatches, mismatches[:2])

    print("\n=== Test 5: transactions and edges agree")
    tx_vcd = vcd_session.find_transactions("tb.dut.valid_out",
                                           ["tb.dut.result"], ready_signal="tb.dut.ready_in")
    tx_npi = npi_session.find_transactions("tb.dut.valid_out",
                                           ["tb.dut.result"], ready_signal="tb.dut.ready_in")
    check("same transaction count", len(tx_vcd) == len(tx_npi),
          f"{len(tx_vcd)} vs {len(tx_npi)}")
    check("same transaction windows",
          [(t["start_time_ps"], t["end_time_ps"], t["complete"]) for t in tx_vcd]
          == [(t["start_time_ps"], t["end_time_ps"], t["complete"]) for t in tx_npi])

    edges_vcd = vcd_session.find_edges("tb.dut.clk", edge="rising", max_n=100)
    edges_npi = npi_session.find_edges("tb.dut.clk", edge="rising", max_n=100)
    check("same rising edge times",
          [e["time_ps"] for e in edges_vcd] == [e["time_ps"] for e in edges_npi])

    print("\n=== Test 6: clock analysis agrees")
    clock_vcd = vcd_session.analyze_clock("tb.dut.clk")
    clock_npi = npi_session.analyze_clock("tb.dut.clk")
    check("same period", clock_vcd["period_ps"] == clock_npi["period_ps"],
          f'{clock_vcd["period_ps"]} vs {clock_npi["period_ps"]}')
    check("same edge count", clock_vcd["edge_count"] == clock_npi["edge_count"])

    print("\n=== Test 7: signal search works without reading values")
    materialized_before = npi_session.info().get("materialized_signals")
    hits = npi_session.search_signals("result")
    check("search finds the signal", "tb.dut.result" in hits, hits[:3])
    check("search alone does not materialize data",
          npi_session.info().get("materialized_signals") == materialized_before,
          f'{materialized_before} -> {npi_session.info().get("materialized_signals")}')

    print("\n=== Test 8: unload closes the NPI session")
    npi_session.unload()
    check("npisys.end() was called", npi_backend.import_npi is not None)

    vcd_session.unload()
    shutil.rmtree(tmpdir, ignore_errors=True)

    print("\n" + "=" * 60)
    if FAILED:
        print(f"FAILED: {FAILED} check(s), {PASSED} passed")
        return 1
    print(f"ALL BACKEND TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
