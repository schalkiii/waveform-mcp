#!/usr/bin/env python3
"""Test suite for waveform_core.WaveformSession."""
import sys
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "skills", "waveform-debug", "scripts"))
os.chdir(os.path.dirname(_HERE))  # the tests below use repo-relative paths
from waveform_debug.core import WaveformSession


def test_load_parse():
    print("=== Test 1: Load & Parse ===")
    session = WaveformSession("tests/test_waveform.vcd", use_cache=False)
    info = session.info()
    print(f"  Signals: {info['signal_count']}")
    print(f"  Max time: {info['max_time_ps']}ps")
    print(f"  Timescale: {info['timescale']}")
    print(f"  Modules: {info['modules']}")
    assert info["signal_count"] == 8, f"Expected 8, got {info['signal_count']}"
    print("  PASS")
    return session


def test_search_signals(session):
    print()
    print("=== Test 2: Search Signals ===")
    results = session.search_signals("valid")
    print(f"  Search 'valid': {results}")
    assert len(results) >= 2
    results = session.search_signals("result")
    print(f"  Search 'result': {results}")
    assert len(results) == 1
    print("  PASS")


def test_snapshot(session):
    print()
    print("=== Test 3: Snapshot ===")
    # At 450ps: valid_out=1, result=0xFA, ready_in=1
    snap = session.snapshot(450, ["valid_out", "result", "mode", "ready_in"])
    print(f"  Time: {snap['time_ps']}ps")
    for sig, val in snap["signals"].items():
        print(f"    {sig}: {val}")
    assert snap["signals"]["valid_out"]["value"] == "1"
    assert "hex" in snap["signals"]["result"]
    assert snap["signals"]["result"]["hex"] == "0x0000000FA"
    print("  PASS")


def test_find_transactions(session):
    print()
    print("=== Test 4: Find Transactions ===")
    txs = session.find_transactions(
        "valid_out", ["result", "mode"], ready_signal="ready_in", max_n=5
    )
    print(f"  Found {len(txs)} transactions")
    for tx in txs:
        print(
            f"    [{tx['index']}] {tx['start_time_ns']:.1f}ns -> {tx['end_time_ns']:.1f}ns "
            f"complete={tx['complete']} result={tx['data']['result'].get('hex', '?')}"
        )
    assert len(txs) == 2, f"Expected 2, got {len(txs)}"
    assert txs[0]["complete"] is True
    assert txs[1]["complete"] is True
    print("  PASS")


def test_next_edge(session):
    print()
    print("=== Test 5: Next Edge ===")
    edge = session.next_edge("valid_out", 0, edge="rising")
    print(f"  Next rising edge of valid_out after 0ps: {edge}")
    assert edge is not None
    assert edge["edge"] == "rising"
    print("  PASS")


def test_ascii_waveform(session):
    print()
    print("=== Test 6: ASCII Waveform ===")
    wave = session.render_ascii(["clk", "valid_out", "ready_in"], 200, 800, width=60)
    print(wave)
    print("  PASS (visual check)")


def test_check_signal_value(session):
    print()
    print("=== Test 7: Check Signal Value ===")
    # At 450ps, result = 0xFA = 250
    check = session.check_signal_value("result", "0xFA", 450)
    print(f"  result == 0xFA at 450ps: match={check['match']}")
    assert check["match"] is True
    check2 = session.check_signal_value("result", "0xFF", 450)
    print(f"  result == 0xFF at 450ps: match={check2['match']}")
    assert check2["match"] is False
    # Test decimal input
    check3 = session.check_signal_value("result", "250", 450)
    print(f"  result == 250 (dec) at 450ps: match={check3['match']}")
    assert check3["match"] is True
    print("  PASS")


def test_protocol_check(session):
    print()
    print("=== Test 8: Protocol Check ===")
    violations = session.check_valid_ready_protocol("valid_out", "ready_in")
    print(f"  Violations: {len(violations)}")
    for v in violations:
        print(f"    {v['type']}: {v['description']}")
    print("  PASS")


def test_cache(session):
    print()
    print("=== Test 9: Cache Save/Load ===")
    cache_path = session.save_cache()
    print(f"  Cache saved: {cache_path}")
    assert os.path.exists(cache_path)

    # Load new session from cache
    session2 = WaveformSession("tests/test_waveform.vcd", use_cache=True)
    info2 = session2.info()
    print(f"  Loaded from cache: {info2['signal_count']} signals")
    assert info2["signal_count"] == 8
    session2.unload()
    print("  PASS")


def test_watch_signals(session):
    print()
    print("=== Test 10: Watch Signals ===")
    events = session.watch_signals(
        ["valid_out", "result"], trigger="valid_out", max_events=5
    )
    print(f"  Found {len(events)} events on valid_out rising edge")
    for e in events:
        print(f"    t={e['time_ns']:.1f}ns valid_out={e['signals']['valid_out'].get('value','?')}")
    assert len(events) >= 1
    print("  PASS")


def test_find_mismatch(session):
    print()
    print("=== Test 11: Find Signal Mismatch ===")
    # valid_in and valid_out should differ at some points
    mismatches = session.find_signal_mismatch("valid_in", "valid_out")
    print(f"  Found {len(mismatches)} mismatches between valid_in and valid_out")
    for m in mismatches[:3]:
        print(f"    t={m['time_ns']:.1f}ns a={m['value_a']} b={m['value_b']}")
    print("  PASS")


def test_list_modules_signals(session):
    print()
    print("=== Test 12: List Modules & Signals ===")
    modules = session.list_modules()
    print(f"  Modules: {modules}")
    signals = session.list_signals(module="tb.dut")
    print(f"  Signals in tb.dut: {len(signals)}")
    for s in signals:
        print(f"    {s['name']} width={s['width']} changes={s['change_count']}")
    assert len(signals) == 8
    print("  PASS")


def main():
    print("=" * 60)
    print("Waveform Core Test Suite")
    print("=" * 60)

    session = test_load_parse()
    test_search_signals(session)
    test_snapshot(session)
    test_find_transactions(session)
    test_next_edge(session)
    test_ascii_waveform(session)
    test_check_signal_value(session)
    test_protocol_check(session)
    test_cache(session)
    test_watch_signals(session)
    test_find_mismatch(session)
    test_list_modules_signals(session)

    print()
    print("=" * 60)
    print("ALL TESTS PASSED")
    print("=" * 60)

    session.unload()

    # Clean up cache
    cache_dir = os.path.join(os.path.dirname(__file__), ".waveform_cache")
    if os.path.exists(cache_dir):
        import shutil
        shutil.rmtree(cache_dir)
        print(f"Cleaned up cache dir: {cache_dir}")


if __name__ == "__main__":
    main()
