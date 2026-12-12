#!/usr/bin/env python3
"""Benchmark: where does wall time go on a real dump?

Reports medians over repeated runs so before/after numbers are comparable.
Usage: python tests/bench.py [dump] [--reps N]
"""
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "skills", "waveform-debug", "scripts"))

from waveform_debug.core import WaveformSession  # noqa: E402
from waveform_debug import analysis  # noqa: E402

DEFAULT = r"D:\workspace\axi2mem\sim\axi2mem_tb.vcd"


def median_time(fn, reps=3):
    times = []
    for _ in range(reps):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return round(statistics.median(times), 3)


def main():
    dump = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else DEFAULT
    reps = 3
    if "--reps" in sys.argv:
        reps = int(sys.argv[sys.argv.index("--reps") + 1])

    size_mb = os.path.getsize(dump) / (1024 * 1024)
    print(f"{os.path.basename(dump)}  {size_mb:.1f} MB  reps={reps}")

    def cold_parse():
        session = WaveformSession(dump, use_cache=False)
        session.unload()

    parse_s = median_time(cold_parse, reps)

    def cached_open():
        session = WaveformSession(dump, use_cache=True)
        session.unload()

    cached_s = median_time(cached_open, reps)

    session = WaveformSession(dump, use_cache=True)
    try:
        names = session.list_signals_names()
        print(f"signals={len(names)} changes={session.info().get('signal_count')}")

        mid = session.info()["max_time_ps"] // 2
        snapshot_s = median_time(lambda: session.snapshot(mid, names[:6]), reps)
        changes_s = median_time(lambda: session.change_list("clk", limit=200000), reps)
        activity_s = median_time(lambda: session.signal_activity_stats(top_n=5), reps)
        x_s = median_time(lambda: analysis.x_scan(session, limit=2, max_signals=50), reps)
    finally:
        session.unload()

    result = {
        "file_mb": round(size_mb, 2),
        "parse_s": parse_s,
        "open_with_cache_s": cached_s,
        "snapshot_s": snapshot_s,
        "change_list_s": changes_s,
        "activity_s": activity_s,
        "x_scan_s": x_s,
    }
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
