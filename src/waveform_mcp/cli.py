#!/usr/bin/env python3
"""
AI-Friendly Waveform Debug Tool for Verilog Simulation.

Refactored to use waveform_core.WaveformSession as the backend.
Original CLI interface is preserved for backward compatibility.

Commands:
  --list-signals [--pattern <kw>]    List all signals in VCD/FSDB
  --watch [sigs] --time <ps>         Snapshot: dump signal values at time
  --watch [sigs] --trigger <sig>     Time-series: track on trigger rising edge
  --watch [sigs] -n N                Time-series: track on first signal changes
  --watch                             Auto-discover snapshot at simulation end

New commands:
  --transactions <valid> --data <sigs> [--ready <sig>] -n N
                                      Find valid-ready transactions
  --ascii <sigs> --time <start-end>  Render ASCII waveform diagram
  --cache                             Enable pickle cache for fast reload

Examples:
  python3 debug_waveform.py --vcd waveform.vcd --list-signals
  python3 debug_waveform.py --vcd waveform.vcd --watch result mode --time 95000 --json
  python3 debug_waveform.py --vcd waveform.vcd --watch result,mode --trigger valid -n 20
  python3 debug_waveform.py --vcd waveform.fsdb --transactions valid_out --data result mode --ready ready_in -n 5
  python3 debug_waveform.py --vcd waveform.vcd --ascii valid_out ready_in result --time 90000-100000
  python3 debug_waveform.py --vcd huge.vcd --cache --watch result --time 95000
"""

import sys
import os
import json
import argparse
from pathlib import Path

# Ensure local imports work regardless of CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from waveform_mcp.core import (
    WaveformSession,
    auto_discover_signals,
    value_to_hex,
    format_signal_value,
    DEBUG_HINTS,
)


def log(msg: str):
    """Print diagnostic message to stderr (keeps stdout clean for JSON output)."""
    print(msg, file=sys.stderr)


def find_waveform_file(given_path: str) -> str:
    """Find waveform file, trying given path then common locations."""
    if os.path.exists(given_path):
        return given_path

    candidates = [
        given_path,
        'waveform.vcd',
        '../waveform.vcd',
        '../../waveform.vcd',
        'flow/sim/waveform.vcd',
        'sim/waveform.vcd',
        'waveform.fsdb',
        '../waveform.fsdb',
        '../../waveform.fsdb',
    ]
    for loc in candidates:
        if os.path.exists(loc):
            return loc

    return None


# ---------------------------------------------------------------------------
# Output formatters (preserve original human-readable format)
# ---------------------------------------------------------------------------

def print_list_signals(session: WaveformSession, pattern: str = None):
    """Print all available signals (original format)."""
    signals = session.list_signals(pattern=pattern)
    info = session.info()

    print(f"\nAvailable Signals ({len(signals)} total):")
    print("=" * 60)

    for sig in signals:
        print(f"  {sig['name']:<40} width={sig['width']:<3} changes={sig['change_count']}")

    print(f"\nTotal signals: {len(signals)}")
    print(f"Simulation time: {info['max_time_ps']} {info['timescale']}")


def print_snapshot(session: WaveformSession, events: list, time_ps: int,
                   title: str = "Snapshot", extra_lines: list = None):
    """Print snapshot output (original human-readable format)."""
    if not events:
        print("No data")
        return

    e = events[0]
    print(f"\n{'=' * 70}")
    print(f"  {title} at t={time_ps} ps ({time_ps/1000:.1f} ns)")
    print(f"{'=' * 70}")

    common_keys = {'clk', 'rst_n', 'mode', 'valid_in', 'valid_out', 'result', 'idle', 'a', 'b'}
    internals = {}
    commons = {}

    for sig, sval in e['signals'].items():
        if sig in common_keys:
            commons[sig] = sval
        else:
            internals[sig] = sval

    if commons:
        print(f"\n--- System Ports ---")
        for sig, sval in commons.items():
            v = sval.get('hex', sval.get('value', 'N/A'))
            print(f"  {sig:<25} = {v}")

    if internals:
        print(f"\n--- Module Internals ---")
        for sig, sval in internals.items():
            v = sval.get('hex', sval.get('value', 'N/A'))
            print(f"  {sig:<25} = {v}")

    if extra_lines:
        print(f"\n--- Result Timeline ---")
        for item in extra_lines:
            print(item)


def print_timeseries(events: list, watch_list: list, trigger: str = None, max_events: int = 10):
    """Print time-series output (original human-readable format)."""
    if not events:
        print("No matching events found")
        return

    trigger_info = f"triggered by {trigger}" if trigger else f"on {watch_list[0]} changes"
    print(f"\n=== Signal Watch ({', '.join(watch_list)}) {trigger_info} ===")
    print(f"Found {len(events)} events (showing last {max_events}):")

    for i, e in enumerate(events):
        print(f"\n  [{i+1}] t={e['time_ns']:>10.1f}ns")
        for sig, sval in e['signals'].items():
            if 'hex' in sval:
                print(f"      {sig:<45} = {sval['hex']}  (bin: {sval['bin']})")
            else:
                print(f"      {sig:<45} = {sval.get('value', 'N/A')}")


def print_transactions(transactions: list, valid_signal: str, ready_signal: str = None):
    """Print transaction analysis output."""
    if not transactions:
        print("No transactions found")
        return

    print(f"\n{'=' * 70}")
    print(f"  Transaction Analysis (valid={valid_signal}"
          f"{', ready=' + ready_signal if ready_signal else ''})")
    print(f"  Found {len(transactions)} transactions")
    print(f"{'=' * 70}")

    for tx in transactions:
        status = "OK" if tx['complete'] else "INCOMPLETE"
        print(f"\n  [{tx['index']}] t={tx['start_time_ns']:>10.1f}ns "
              f"-> {tx['end_time_ns']:>10.1f}ns "
              f"(dur={tx['duration_ns']:.1f}ns) [{status}]")
        for sig, sval in tx['data'].items():
            if 'hex' in sval:
                print(f"      {sig:<40} = {sval['hex']}  (bin: {sval['bin']})")
            else:
                print(f"      {sig:<40} = {sval.get('value', 'N/A')}")


def print_ascii_waveform(waveform_str: str, signals: list, time_start: int, time_end: int):
    """Print ASCII waveform."""
    print(f"\nASCII Waveform: {', '.join(signals)}")
    print(f"Time range: {time_start}ps - {time_end}ps ({time_start/1000:.1f}ns - {time_end/1000:.1f}ns)")
    print("=" * 90)
    print(waveform_str)
    print("=" * 90)


# ---------------------------------------------------------------------------
# Legacy probe mode (original --signals + --time behavior)
# ---------------------------------------------------------------------------

def legacy_probe(session: WaveformSession, signal_list: list, probe_time: int, as_json: bool):
    """Original legacy probe behavior."""
    print(f"\nSignal values at t={probe_time} ps ({probe_time/1000:.1f} ns):")
    print("=" * 60)

    results = {}
    for sig in signal_list:
        full = session.resolve_signal(sig)
        if full is None:
            print(f"  {sig:<50} = N/A")
            results[sig] = None
            continue

        from waveform_mcp.core import binary_search_value
        vcd = session._vcd
        val = binary_search_value(vcd.signals[full], probe_time)
        width = vcd.signal_widths.get(full, len(val) if val else 0)

        if val is not None:
            if all(c in '01' for c in val) and len(val) > 1:
                hex_val = value_to_hex(val)
                decimal = int(val, 2) if width <= 64 else None
                print(f"  {sig:<50} = bin={val}  hex={hex_val}" +
                      (f"  dec={decimal}" if decimal is not None else ""))
                results[sig] = {'binary': val, 'hex': hex_val, 'decimal': decimal, 'width': width}
            else:
                print(f"  {sig:<50} = {val}")
                results[sig] = {'value': val}
        else:
            print(f"  {sig:<50} = N/A")
            results[sig] = None

    if as_json:
        print(json.dumps(results, indent=2, default=str))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description='AI-Friendly Waveform Debug Tool — universal signal watch',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --vcd waveform.vcd --list-signals
  %(prog)s --vcd waveform.vcd --list-signals --pattern valid
  %(prog)s --vcd waveform.vcd --watch result,mode --time 9500 --json
  %(prog)s --vcd waveform.vcd --watch --time 9500 --json
  %(prog)s --vcd waveform.vcd --watch
  %(prog)s --vcd waveform.vcd --watch result,mode --trigger valid -n 20
  %(prog)s --vcd waveform.vcd --watch error
  %(prog)s --vcd waveform.vcd --watch valid result --time 95000-97500
  %(prog)s --vcd waveform.vcd --transactions valid_out --data result mode --ready ready_in -n 5
  %(prog)s --vcd waveform.vcd --ascii valid_out ready_in result --time 90000-100000
  %(prog)s --vcd waveform.fsdb --watch result --time 95000
  %(prog)s --vcd huge.vcd --cache --watch result --time 95000
        """
    )

    # File input
    parser.add_argument('--vcd', default='../../waveform.vcd',
                        help='Path to VCD or FSDB waveform file')
    parser.add_argument('--cache', action='store_true',
                        help='Enable pickle cache for fast reload of large files')
    parser.add_argument('--no-cache', action='store_true',
                        help='Disable cache, force re-parse')
    parser.add_argument('--fsdb2vcd', type=str, default=None,
                        help='Path to fsdb2vcd executable (auto-detected if not set)')

    # Legacy signal probe
    parser.add_argument('--signals', nargs='*', default=[],
                        help='Signal names to probe (legacy, space-separated)')

    # Time
    parser.add_argument('--time', type=str, default=None,
                        help='Timestamp in ps, or time window as START-END (e.g., 95000-97500). '
                             'Single value: snapshot at that time. '
                             'Window: trace all changes within [START, END].')

    # List signals
    parser.add_argument('--list-signals', action='store_true',
                        help='List all available signals')
    parser.add_argument('--pattern', type=str, default=None,
                        help='Filter signals by name pattern (used with --list-signals)')

    # Watch mode (universal)
    parser.add_argument('--watch', nargs='*', default=None,
                        help='Signal names (space-separated) to watch. '
                             'With --time <ps> -> snapshot at that time. '
                             'With --time START-END -> time-windowed trace. '
                             'Without --time -> time-series or free-running. '
                             'Use --watch alone (no signal list) for auto-discover.')
    parser.add_argument('--trigger', type=str, default=None,
                        help='Trigger signal: only report on rising edge (0->1).')
    parser.add_argument('-n', '--max-events', type=int, default=10,
                        help='Max events in time-series / transactions mode (default: 10)')

    # Transaction analysis (new)
    parser.add_argument('--transactions', type=str, default=None, metavar='VALID_SIGNAL',
                        help='Find valid-ready transactions. Specify the valid signal name.')
    parser.add_argument('--data', nargs='*', default=[], metavar='SIGNAL',
                        help='Data signals to capture at each transaction start (with --transactions)')
    parser.add_argument('--ready', type=str, default=None, metavar='READY_SIGNAL',
                        help='Ready signal name for transaction completion (with --transactions)')

    # ASCII waveform (new)
    parser.add_argument('--ascii', nargs='*', default=None, metavar='SIGNAL',
                        help='Render ASCII waveform diagram for the given signals. '
                             'Use with --time START-END to specify time range.')
    parser.add_argument('--width', type=int, default=80,
                        help='Width of ASCII waveform in characters (default: 80)')

    # Output
    parser.add_argument('--json', action='store_true',
                        help='Output results as JSON (diagnostic info goes to stderr)')

    args = parser.parse_args()

    # --- Find and load waveform ---
    vcd_path = find_waveform_file(args.vcd)
    if vcd_path is None:
        log(f"Error: Waveform file not found at {args.vcd}")
        sys.exit(1)

    use_cache = args.cache and not args.no_cache

    log(f"Loading waveform: {vcd_path}")
    if use_cache:
        log("Cache enabled")

    try:
        session = WaveformSession(vcd_path, use_cache=use_cache,
                                  fsdb2vcd_path=args.fsdb2vcd)
    except Exception as e:
        log(f"Error loading waveform: {e}")
        sys.exit(1)

    info = session.info()
    log(f"Loaded: {info['signal_count']} signals, "
        f"{info['max_time_ps']} {info['timescale']} max time, "
        f"format={info['source_format']}")

    # --- Parse --time ---
    snap_time = None
    time_window = None
    if args.time is not None:
        time_str = args.time.strip()
        if '-' in time_str:
            parts = time_str.split('-')
            try:
                t_start, t_end = int(parts[0]), int(parts[1])
                time_window = [min(t_start, t_end), max(t_start, t_end)]
            except ValueError:
                log(f"Error: invalid time window format '{time_str}', expected START-END")
                sys.exit(1)
        else:
            try:
                snap_time = int(time_str)
            except ValueError:
                log(f"Error: invalid time value '{time_str}'")
                sys.exit(1)

    # --- list-signals ---
    if args.list_signals:
        if args.json:
            signals = session.list_signals(pattern=args.pattern)
            print(json.dumps({"signals": signals, "count": len(signals)}, indent=2, default=str))
        else:
            print_list_signals(session, args.pattern)
        return

    # --- transactions mode (new) ---
    if args.transactions is not None:
        data_signals = args.data if args.data else ['result']
        transactions = session.find_transactions(
            args.transactions, data_signals,
            ready_signal=args.ready, max_n=args.max_events
        )
        if args.json:
            print(json.dumps({"transactions": transactions, "count": len(transactions)},
                             indent=2, default=str))
        else:
            print_transactions(transactions, args.transactions, args.ready)
        return

    # --- ascii waveform mode (new) ---
    if args.ascii is not None:
        signals = args.ascii if args.ascii else ['valid_out', 'result']
        if time_window is None:
            # Default: last 10% of simulation
            default_end = info['max_time_ps']
            default_start = int(default_end * 0.9)
            time_window = [default_start, default_end]

        waveform_str = session.render_ascii(
            signals, time_window[0], time_window[1], width=args.width
        )
        if args.json:
            print(json.dumps({
                "waveform": waveform_str,
                "signals": signals,
                "time_start": time_window[0],
                "time_end": time_window[1],
            }, indent=2, default=str))
        else:
            print_ascii_waveform(waveform_str, signals, time_window[0], time_window[1])
        return

    # --- watch mode (universal) ---
    if args.watch is not None:
        watch_list = args.watch  # list, e.g. ['valid', 'result']

        if snap_time is not None:
            # === Snapshot mode ===
            use_time = snap_time if snap_time else info['max_time_ps']

            if not watch_list:
                # Auto-discover
                from waveform_mcp.core import detect_mode_at_time
                mode_bit = detect_mode_at_time(session, use_time)
                discovered = auto_discover_signals(session, mode_bit)
                resolved_override = {sig.split('.')[-1]: sig for sig in discovered}
            else:
                resolved_override = {}
                for name in watch_list:
                    full = session.resolve_signal(name)
                    if full:
                        resolved_override[name] = full

            if not resolved_override:
                log("No signals to snapshot")
                return

            # Build snapshot
            watch_vals = {}
            for short_name, full_path in resolved_override.items():
                from waveform_mcp.core import binary_search_value
                vcd = session._vcd
                val = binary_search_value(vcd.signals[full_path], use_time)
                width = vcd.signal_widths.get(full_path, len(val) if val else 0)
                watch_vals[short_name] = format_signal_value(val, width)

            events = [{
                'time_ps': use_time,
                'time_ns': use_time / 1000.0,
                'signals': watch_vals,
            }]

            if not args.json:
                extra = None
                if not args.watch:
                    extra_lines = []
                    for delta in [-360, -240, -120, 0]:
                        t = use_time + delta * 1000
                        if t < 0:
                            continue
                        result_sig = session.resolve_signal('result')
                        if result_sig:
                            from waveform_mcp.core import binary_search_value
                            vcd = session._vcd
                            r_val = binary_search_value(vcd.signals[result_sig], t)
                            if r_val and all(c in '01' for c in r_val):
                                extra_lines.append(f"  result[{t/1000:.0f}ns] = {value_to_hex(r_val)}")
                    if extra_lines:
                        extra = extra_lines

                print_snapshot(session, events, use_time,
                              title="Auto-discover Snapshot" if not args.watch else "Signal Snapshot",
                              extra_lines=extra)
            else:
                print(json.dumps(events, indent=2, default=str))

        elif time_window is not None:
            # === Time window mode ===
            events = session.watch_signals(
                watch_list, trigger=None,
                time_window=time_window, max_events=args.max_events
            )
            if not args.json:
                print(f"\nTime Window: {time_window[0]}ps - {time_window[1]}ps "
                      f"({time_window[0]/1000:.0f}-{time_window[1]/1000:.0f}ns)")
                if not events:
                    print("  (no events in window)")
                else:
                    print_timeseries(events, watch_list, args.trigger, args.max_events)
            else:
                print(json.dumps(events, indent=2, default=str))

        else:
            # === Time-series / free-running mode ===
            events = session.watch_signals(
                watch_list, trigger=args.trigger,
                time_window=None, max_events=args.max_events
            )
            if not args.json:
                print_timeseries(events, watch_list, args.trigger, args.max_events)
            else:
                print(json.dumps(events, indent=2, default=str))
        return

    # --- Legacy probe mode (--signals + --time) ---
    signal_list = list(args.signals) if args.signals else []
    if not signal_list:
        signal_list = ['clk', 'rst_n', 'mode', 'valid_in', 'valid_out', 'result']

    probe_time = snap_time if snap_time else info['max_time_ps']
    legacy_probe(session, signal_list, probe_time, args.json)


if __name__ == '__main__':
    main()
