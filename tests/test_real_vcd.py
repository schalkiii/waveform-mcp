#!/usr/bin/env python3
"""Test waveform_core with a real VCD/FSDB file.
Records performance, correctness, and any bugs/issues.

Usage:
  python test_real_vcd.py <path_to_vcd_or_fsdb>
  python test_real_vcd.py  # uses test_waveform.vcd in current directory
"""
import sys
import os
import time
import json

# Make the package importable from a plain checkout
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "skills", "waveform-debug", "scripts"))

from waveform_debug.core import WaveformSession


def test_load(vcd_path):
    """Test 1: Load and parse performance."""
    print("\n" + "=" * 70)
    print(f"TEST 1: Load & Parse — {os.path.basename(vcd_path)}")
    print("=" * 70)

    file_size_mb = os.path.getsize(vcd_path) / (1024 * 1024)
    print(f"  File size: {file_size_mb:.2f} MB")

    start = time.time()
    try:
        session = WaveformSession(vcd_path, use_cache=False)
        parse_time = time.time() - start
        info = session.info()

        print(f"  Parse time: {parse_time:.2f}s")
        print(f"  Signals: {info['signal_count']}")
        print(f"  Modules: {info['module_count']}")
        print(f"  Max time: {info['max_time_ps']} ps ({info['max_time_ns']:.2f} ns)")
        print(f"  Timescale: '{info['timescale']}'")
        print(f"  Date: {info['date']}")
        print(f"  Version: {info['version']}")
        print(f"  Source format: {info['source_format']}")
        print(f"  Modules list (first 20): {info['modules'][:20]}")

        # Check for potential issues
        issues = []
        if info['timescale'] == '':
            issues.append("TIMESCALE EMPTY — parser may not handle multi-line timescale")
        if info['signal_count'] == 0:
            issues.append("ZERO SIGNALS — parse failed")
        if info['max_time_ps'] == 0:
            issues.append("MAX TIME ZERO — no value changes parsed")

        if issues:
            print("\n  [ISSUES]")
            for issue in issues:
                print(f"    - {issue}")
        else:
            print("\n  [OK] No obvious issues")

        return session, info, parse_time
    except Exception as e:
        print(f"  [ERROR] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        return None, None, None


def test_modules_signals(session):
    """Test 2: Module and signal listing."""
    print("\n" + "=" * 70)
    print("TEST 2: Modules & Signals")
    print("=" * 70)

    modules = session.list_modules()
    print(f"  Total modules: {len(modules)}")
    for m in modules[:15]:
        sigs = session.list_signals(module=m)
        print(f"    {m}: {len(sigs)} signals")
    if len(modules) > 15:
        print(f"    ... and {len(modules) - 15} more")

    # List all signals (top-level summary)
    all_signals = session.list_signals()
    print(f"\n  Total signals: {len(all_signals)}")

    # Show signal width distribution
    width_dist = {}
    for s in all_signals:
        w = s['width']
        width_dist[w] = width_dist.get(w, 0) + 1
    print(f"  Width distribution: {dict(sorted(width_dist.items()))}")

    # Show signals with most changes
    sorted_by_changes = sorted(all_signals, key=lambda x: x['change_count'], reverse=True)
    print(f"\n  Top 10 signals by change count:")
    for s in sorted_by_changes[:10]:
        print(f"    {s['change_count']:>8}  {s['name']} (width={s['width']})")

    return all_signals


def test_search(session):
    """Test 3: Signal search with various patterns."""
    print("\n" + "=" * 70)
    print("TEST 3: Signal Search")
    print("=" * 70)

    test_patterns = [
        ("valid", "auto"),
        ("ready", "auto"),
        ("data", "auto"),
        ("clk", "auto"),
        ("rst", "auto"),
        ("awvalid", "auto"),
        ("wvalid", "auto"),
        ("arvalid", "auto"),
        ("rvalid", "auto"),
        ("bvalid", "auto"),
        ("aw.*valid", "regex"),
        ("mem_", "auto"),
    ]

    for pattern, mode in test_patterns:
        try:
            results = session.search_signals(pattern, match_mode=mode)
            print(f"  [{mode:6}] '{pattern}': {len(results)} matches")
            for r in results[:3]:
                print(f"           {r}")
            if len(results) > 3:
                print(f"           ... and {len(results) - 3} more")
        except Exception as e:
            print(f"  [{mode:6}] '{pattern}': ERROR — {e}")


def test_snapshot(session, info):
    """Test 4: Snapshot at various times."""
    print("\n" + "=" * 70)
    print("TEST 4: Snapshot")
    print("=" * 70)

    # Find some interesting signals
    valid_sigs = session.search_signals("valid")
    ready_sigs = session.search_signals("ready")
    data_sigs = session.search_signals("data")

    watch_sigs = []
    if valid_sigs:
        watch_sigs.append(valid_sigs[0].split('.')[-1])
    if ready_sigs:
        watch_sigs.append(ready_sigs[0].split('.')[-1])
    if data_sigs:
        watch_sigs.append(data_sigs[0].split('.')[-1])

    if not watch_sigs:
        watch_sigs = ["clk", "rst_n"]

    print(f"  Watching signals: {watch_sigs}")

    # Test at various time points
    max_time = info['max_time_ps']
    test_times = [0, max_time // 4, max_time // 2, max_time * 3 // 4, max_time]

    for t in test_times:
        start = time.time()
        try:
            snap = session.snapshot(t, watch_sigs)
            elapsed = time.time() - start
            print(f"\n  t={t}ps ({t/1000:.2f}ns) [query: {elapsed*1000:.1f}ms]")
            for sig, val in snap['signals'].items():
                if 'hex' in val:
                    print(f"    {sig}: {val['hex']} (bin={val['bin'][:20]}...)")
                else:
                    print(f"    {sig}: {val.get('value', val)}")
        except Exception as e:
            print(f"\n  t={t}ps: ERROR — {e}")


def test_edges(session):
    """Test 5: Edge detection."""
    print("\n" + "=" * 70)
    print("TEST 5: Edge Detection")
    print("=" * 70)

    # Find a clock signal
    clk_sigs = session.search_signals("clk")
    if not clk_sigs:
        print("  No clock signal found, skipping")
        return

    clk = clk_sigs[0]
    print(f"  Clock signal: {clk}")

    # Find all rising edges
    start = time.time()
    edges = session.find_edges(clk, edge="rising", max_n=20)
    elapsed = time.time() - start
    print(f"\n  Rising edges (first 20): {len(edges)} found in {elapsed*1000:.1f}ms")
    for e in edges[:5]:
        print(f"    t={e['time_ps']}ps ({e['time_ns']:.2f}ns)")
    if len(edges) > 5:
        print(f"    ... and {len(edges) - 5} more")

    # Test next_edge
    if edges:
        first_edge_time = edges[0]['time_ps']
        next_e = session.next_edge(clk, first_edge_time, edge="rising")
        print(f"\n  Next rising edge after {first_edge_time}ps: {next_e}")

        prev_e = session.prev_edge(clk, first_edge_time + 1000, edge="rising")
        print(f"  Prev rising edge before {first_edge_time + 1000}ps: {prev_e}")


def test_watch_signals(session):
    """Test 6: Watch signals with trigger."""
    print("\n" + "=" * 70)
    print("TEST 6: Watch Signals (trigger mode)")
    print("=" * 70)

    # Find valid and data signals
    valid_sigs = session.search_signals("valid")
    data_sigs = session.search_signals("data")

    if not valid_sigs:
        print("  No valid signal found, skipping")
        return

    trigger = valid_sigs[0].split('.')[-1]
    watch = [trigger]
    if data_sigs:
        watch.append(data_sigs[0].split('.')[-1])

    print(f"  Trigger: {trigger}")
    print(f"  Watch: {watch}")

    start = time.time()
    try:
        events = session.watch_signals(watch, trigger=trigger, max_events=10)
        elapsed = time.time() - start
        print(f"\n  Found {len(events)} events in {elapsed*1000:.1f}ms")
        for i, e in enumerate(events[:5]):
            print(f"\n  [{i}] t={e['time_ns']:.2f}ns")
            for sig, val in e['signals'].items():
                if 'hex' in val:
                    print(f"       {sig}: {val['hex']}")
                else:
                    print(f"       {sig}: {val.get('value', val)}")
    except Exception as e:
        print(f"  ERROR: {e}")
        import traceback
        traceback.print_exc()


def test_transactions(session):
    """Test 7: Transaction analysis — the most important feature for AXI."""
    print("\n" + "=" * 70)
    print("TEST 7: Transaction Analysis (AXI valid-ready)")
    print("=" * 70)

    # AXI has 5 channels: AW, W, B, AR, R
    # Each has valid/ready
    axi_channels = {
        'AW': ['awvalid', 'awready', 'awaddr', 'awlen', 'awsize', 'awburst'],
        'W':  ['wvalid', 'wready', 'wdata', 'wstrb', 'wlast'],
        'B':  ['bvalid', 'bready', 'bresp'],
        'AR': ['arvalid', 'arready', 'araddr', 'arlen', 'arsize', 'arburst'],
        'R':  ['rvalid', 'rready', 'rdata', 'rresp', 'rlast'],
    }

    for channel, sigs in axi_channels.items():
        valid_sig = sigs[0]
        ready_sig = sigs[1]
        data_sigs = sigs[2:]

        # Check if these signals exist
        found_valid = session.search_signals(valid_sig)
        if not found_valid:
            print(f"\n  [{channel}] {valid_sig} not found, skipping")
            continue

        print(f"\n  [{channel}] valid={found_valid[0]}")

        # Resolve data signals
        resolved_data = []
        for ds in data_sigs:
            found = session.search_signals(ds)
            if found:
                resolved_data.append(found[0].split('.')[-1])

        print(f"    Data signals: {resolved_data}")

        ready_found = session.search_signals(ready_sig)
        ready_arg = ready_found[0].split('.')[-1] if ready_found else None
        if ready_arg:
            print(f"    Ready: {ready_arg}")

        start = time.time()
        try:
            txs = session.find_transactions(
                found_valid[0].split('.')[-1],
                resolved_data,
                ready_signal=ready_arg,
                max_n=5
            )
            elapsed = time.time() - start
            print(f"    Found {len(txs)} transactions in {elapsed*1000:.1f}ms")

            for tx in txs[:3]:
                print(f"      [{tx['index']}] {tx['start_time_ns']:.2f}ns -> "
                      f"{tx['end_time_ns']:.2f}ns "
                      f"(dur={tx['duration_ns']:.2f}ns) "
                      f"complete={tx['complete']}")
                for sig, val in tx['data'].items():
                    if 'hex' in val:
                        print(f"           {sig}: {val['hex']}")
                    else:
                        print(f"           {sig}: {val.get('value', val)}")
        except Exception as e:
            print(f"    ERROR: {e}")
            import traceback
            traceback.print_exc()


def test_ascii(session, info):
    """Test 8: ASCII waveform rendering."""
    print("\n" + "=" * 70)
    print("TEST 8: ASCII Waveform Rendering")
    print("=" * 70)

    # Find clk, valid, ready
    clk_sigs = session.search_signals("clk")
    valid_sigs = session.search_signals("valid")
    ready_sigs = session.search_signals("ready")

    render_sigs = []
    if clk_sigs:
        render_sigs.append(clk_sigs[0].split('.')[-1])
    if valid_sigs:
        render_sigs.append(valid_sigs[0].split('.')[-1])
    if ready_sigs:
        render_sigs.append(ready_sigs[0].split('.')[-1])

    if len(render_sigs) < 2:
        print("  Not enough signals for rendering, skipping")
        return

    # Pick a time window in the middle of simulation
    max_time = info['max_time_ps']
    start_t = max_time // 2
    end_t = start_t + min(max_time // 10, 100000)  # 10% of sim or 100ns

    print(f"  Signals: {render_sigs}")
    print(f"  Time window: {start_t}ps - {end_t}ps ({start_t/1000:.1f}ns - {end_t/1000:.1f}ns)")

    start = time.time()
    try:
        wave = session.render_ascii(render_sigs, start_t, end_t, width=80)
        elapsed = time.time() - start
        print(f"  Render time: {elapsed*1000:.1f}ms")
        print()
        print(wave)
    except Exception as e:
        print(f"  ERROR: {e}")
        import traceback
        traceback.print_exc()


def test_protocol_check(session):
    """Test 9: Valid-ready protocol checking."""
    print("\n" + "=" * 70)
    print("TEST 9: Protocol Check (valid-ready)")
    print("=" * 70)

    valid_sigs = session.search_signals("valid")
    ready_sigs = session.search_signals("ready")

    if not valid_sigs or not ready_sigs:
        print("  No valid/ready signals found, skipping")
        return

    # Test first valid/ready pair
    valid = valid_sigs[0].split('.')[-1]
    ready = ready_sigs[0].split('.')[-1]

    print(f"  Checking: valid={valid}, ready={ready}")

    start = time.time()
    try:
        violations = session.check_valid_ready_protocol(valid, ready)
        elapsed = time.time() - start
        print(f"  Check time: {elapsed*1000:.1f}ms")
        print(f"  Violations found: {len(violations)}")

        for v in violations[:10]:
            print(f"    t={v['time_ns']:.2f}ns [{v['type']}]: {v['description'][:80]}")
    except Exception as e:
        print(f"  ERROR: {e}")
        import traceback
        traceback.print_exc()


def test_cache(vcd_path):
    """Test 10: Cache save/load performance."""
    print("\n" + "=" * 70)
    print("TEST 10: Cache Performance")
    print("=" * 70)

    # First load with cache enabled
    print("  Loading with cache enabled (first time — will parse and save)...")
    start = time.time()
    session1 = WaveformSession(vcd_path, use_cache=True)
    first_time = time.time() - start
    info1 = session1.info()
    session1.unload()
    print(f"    First load: {first_time:.2f}s")

    # Second load — should hit cache
    print("  Loading again (should hit cache)...")
    start = time.time()
    session2 = WaveformSession(vcd_path, use_cache=True)
    second_time = time.time() - start
    info2 = session2.info()
    session2.unload()
    print(f"    Cache load: {second_time:.2f}s")
    print(f"    Speedup: {first_time/second_time:.1f}x" if second_time > 0 else "    Speedup: N/A")

    # Verify data integrity
    if info1['signal_count'] == info2['signal_count'] and info1['max_time_ps'] == info2['max_time_ps']:
        print("    Data integrity: OK")
    else:
        print("    Data integrity: MISMATCH!")
        print(f"      First: {info1['signal_count']} signals, {info1['max_time_ps']}ps")
        print(f"      Second: {info2['signal_count']} signals, {info2['max_time_ps']}ps")

    # Clean up cache
    cache_dir = os.path.join(os.path.dirname(vcd_path), ".waveform_cache")
    if os.path.exists(cache_dir):
        import shutil
        shutil.rmtree(cache_dir)
        print(f"    Cleaned cache dir: {cache_dir}")


def main():
    # Accept VCD path from command line, or use test_waveform.vcd
    if len(sys.argv) > 1:
        test_vcd = sys.argv[1]
    else:
        test_vcd = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests/test_waveform.vcd")

    if not os.path.exists(test_vcd):
        print(f"VCD not found: {test_vcd}")
        print("Usage: python test_real_vcd.py <path_to_vcd_or_fsdb>")
        return

    print("=" * 70)
    print(f"REAL VCD TEST SUITE — {os.path.basename(test_vcd)}")
    print("=" * 70)

    # Test 1: Load
    session, info, parse_time = test_load(test_vcd)
    if session is None:
        print("\nFailed to load VCD, cannot continue testing")
        return

    # Test 2: Modules & signals
    test_modules_signals(session)

    # Test 3: Search
    test_search(session)

    # Test 4: Snapshot
    test_snapshot(session, info)

    # Test 5: Edges
    test_edges(session)

    # Test 6: Watch signals
    test_watch_signals(session)

    # Test 7: Transactions (most important for AXI)
    test_transactions(session)

    # Test 8: ASCII waveform
    test_ascii(session, info)

    # Test 9: Protocol check
    test_protocol_check(session)

    # Unload before cache test
    session.unload()

    # Test 10: Cache
    test_cache(test_vcd)

    print("\n" + "=" * 70)
    print("TEST SUITE COMPLETE")
    print("=" * 70)


if __name__ == "__main__":
    main()
