#!/usr/bin/env python3
"""
Command-line front end: one subcommand per question, JSON on stdout.

This is what the accompanying Skill teaches an agent to call. Each command
answers one question a debug session actually asks ("what is this signal at
this time", "where did the AXI write burst go wrong") instead of mirroring
the library's method list one-to-one.

Reads VCD on any machine (pure stdlib) and FSDB through Verdi NPI when it is
available; `doctor` reports which reader this machine will use.

Every command prints JSON unless --text is passed. Failures print a one-line
JSON object on stderr and exit with code 2, never a traceback.
"""

import argparse
import json
import os
import platform
import sys
from typing import Any, Dict, List, Optional

from .core import WaveformSession, coerce_time_to_ps
from . import backends

COMMANDS = [
    "doctor", "info", "signals", "value", "watch", "edges", "transactions",
    "x", "fsm", "axi", "protocol", "clock", "activity", "ascii", "diff",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _emit(payload: Any, text: Optional[str] = None, text_mode: bool = False) -> None:
    """Print human text when asked for it, otherwise JSON."""
    if text_mode and text is not None:
        print(text)
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _open(args) -> WaveformSession:
    prefer = None if getattr(args, "backend", "auto") == "auto" else args.backend
    return WaveformSession(
        args.file,
        use_cache=not getattr(args, "no_cache", False),
        backend=prefer,
    )


def _ns(ps: Any) -> Optional[float]:
    if ps is None:
        return None
    return round(ps / 1000.0, 4)


def _parse_window(value):
    """Parse a time window into (start_ps, end_ps).

    Accepts one string with a dash ("100ns-2us") or two separate values
    (["100ns", "2us"]). Returns (None, None) when absent.
    """
    if not value:
        return None, None
    if isinstance(value, (list, tuple)):
        if len(value) == 2:
            return coerce_time_to_ps(value[0]), coerce_time_to_ps(value[1])
        if len(value) == 1:
            value = value[0]
        else:
            raise ValueError(
                f"expected START END or START-END, got {len(value)} values: {value}")
    if "-" not in value:
        raise ValueError(f"expected START END or START-END, got {value!r}")
    left, right = value.split("-", 1)
    return coerce_time_to_ps(left), coerce_time_to_ps(right)


def _val(v: Dict[str, Any]) -> str:
    """Short printable form of one snapshot entry."""
    if "error" in v:
        return f"<{v['error']}>"
    return v.get("hex") or v.get("bin") or "?"


def _add_common(sp, needs_file: bool = True) -> None:
    if needs_file:
        sp.add_argument("file", help="waveform file (.vcd, or .fsdb when Verdi is present)")
    sp.add_argument("--backend", choices=["auto", "vcd", "npi"], default="auto",
                    help="force a reader (default: auto by extension and availability)")
    sp.add_argument("--no-cache", action="store_true",
                    help="skip the VCD pickle cache")
    sp.add_argument("--text", action="store_true", help="human-readable output instead of JSON")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_doctor(args) -> int:
    from .backends import npi as npi_backend

    report: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cwd": os.getcwd(),
        "env": {
            "VERDI_HOME": os.environ.get("VERDI_HOME"),
            "NOVAS_HOME": os.environ.get("NOVAS_HOME"),
        },
        "backends": backends.availability_report(),
        "npi_api": (npi_backend.api_report() if args.dump_api
                    else {"importable": npi_backend.available(),
                          "hint": "pass --dump-api for the full NPI surface"}),
    }
    if args.sample:
        from time import perf_counter
        t0 = perf_counter()
        try:
            session = WaveformSession(args.sample, use_cache=False)
            elapsed = perf_counter() - t0
            info = session.info()
            report["sample"] = {
                "path": args.sample,
                "load_seconds": round(elapsed, 3),
                "backend": info.get("backend"),
                "signals": info.get("signal_count"),
                "max_time_ns": info.get("max_time_ns"),
                "materialized_signals": info.get("materialized_signals"),
            }
            session.unload()
        except Exception as exc:  # noqa: BLE001 - a broken sample must not hide the report
            report["sample"] = {"path": args.sample, "error": str(exc)}

    text = (f"python {report['python']} on {report['platform']}\n"
            f"VERDI_HOME={report['env']['VERDI_HOME']}\n"
            f"vcd reader: {report['backends']['vcd']['available']}\n"
            f"npi reader: {report['backends']['npi']['available']}"
            f"  ({report['backends']['npi'].get('note', '')})")
    _emit(report, text, args.text)
    return 0


def cmd_info(args) -> int:
    session = _open(args)
    try:
        payload = session.info()
        payload["modules"] = session.list_modules()[:200]
        text = (f"{payload['path']}\n"
                f"backend={payload.get('backend')} format={payload.get('source_format')}\n"
                f"signals={payload['signal_count']} modules={payload['module_count']}\n"
                f"time=0..{payload['max_time_ns']}ns timescale={payload['timescale']}")
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_signals(args) -> int:
    session = _open(args)
    try:
        if args.match:
            names = session.search_signals(
                args.match, match_mode=args.mode,
                exclude_constants=not args.keep_constants)
            rows = [{"name": n, "width": session.signal_width(n)} for n in names]
        else:
            rows = session.list_signals(module=args.module)
        total = len(rows)
        rows = rows[: args.limit] if args.limit else rows
        payload = {"count": total, "returned": len(rows), "signals": rows}
        text = "\n".join(f"{r['name']}  (w={r.get('width')})" for r in rows) or "(no match)"
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_value(args) -> int:
    session = _open(args)
    try:
        names = [session.resolve_signal(s) or s for s in args.signal]
        if args.all:
            payload = {"signals": [
                {"signal": name, "changes": session.change_list(name, limit=args.limit)}
                for name in names]}
            text = "\n\n".join(
                f"{item['signal']}  ({len(item['changes'])} changes)\n" + "\n".join(
                    f"  {_ns(c['time_ps'])}ns  {c.get('hex') or c.get('bin')}"
                    for c in item["changes"])
                for item in payload["signals"])
        else:
            times = args.at or [f"{session.info()['max_time_ns']}ns"]
            payload = {"snapshots": []}
            for t in times:
                snap = session.snapshot(coerce_time_to_ps(t), names)
                snap["requested_time"] = str(t)
                payload["snapshots"].append(snap)
            lines = []
            for snap in payload["snapshots"]:
                lines.append(f"@ {snap['time_ns']}ns")
                for name, v in snap["signals"].items():
                    lines.append(f"  {name} = {_val(v)}")
            text = "\n".join(lines)
            looked_up = [v for snap in payload["snapshots"]
                         for v in snap["signals"].values()]
            if looked_up and all("error" in v for v in looked_up):
                # every name was wrong: that is a caller mistake, not an answer
                raise ValueError("; ".join(sorted({v["error"] for v in looked_up})))
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_watch(args) -> int:
    session = _open(args)
    try:
        names = [session.resolve_signal(s) or s for s in args.signal]
        window = _parse_window(args.window) if args.window else None
        events = session.watch_signals(
            names,
            trigger=session.resolve_signal(args.trigger) if args.trigger else None,
            time_window=window,
            max_events=args.max,
            trigger_on=args.trigger_on,
        )
        payload = {"count": len(events), "events": events}
        head = "time(ns)   " + "  ".join(names) + "   triggered_by"
        lines = [head]
        for ev in events:
            cells = "  ".join(_val(ev["signals"].get(n, {})) for n in names)
            lines.append(f"{ev['time_ns']:<10} {cells}   {ev.get('triggered_by', '-')}")
        _emit(payload, "\n".join(lines), args.text)
    finally:
        session.unload()
    return 0


def cmd_edges(args) -> int:
    session = _open(args)
    try:
        name = session.resolve_signal(args.signal) or args.signal
        edges = session.find_edges(name, edge=args.edge, max_n=args.scan)
        if args.window:
            lo, hi = _parse_window(args.window)
        else:
            lo = coerce_time_to_ps(args.from_time) if args.from_time else None
            hi = coerce_time_to_ps(args.to_time) if args.to_time else None
        if lo is not None:
            edges = [e for e in edges if e["time_ps"] >= lo]
        if hi is not None:
            edges = [e for e in edges if e["time_ps"] <= hi]
        edges = edges[: args.limit]
        payload = {"signal": name, "count": len(edges), "edges": edges}
        text = "\n".join(f"{e['time_ns']}ns  {e['edge']}  {e['from_value']}->{e['to_value']}"
                         for e in edges) or "(no edges in range)"
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_transactions(args) -> int:
    session = _open(args)
    try:
        valid = session.resolve_signal(args.valid) or args.valid
        ready = (session.resolve_signal(args.ready) or args.ready) if args.ready else None
        data = [session.resolve_signal(d) or d for d in (args.data or [])]
        txs = session.find_transactions(valid, data, ready_signal=ready, max_n=args.max)

        payload: Dict[str, Any] = {
            "valid": valid, "ready": ready, "count": len(txs), "transactions": txs,
        }
        lines = [f"{len(txs)} transactions on {valid}"
                 + (f" acked by {ready}" if ready else "")]
        for tx in txs:
            captured = "  ".join(f"{k.split('.')[-1]}={_val(v)}"
                                 for k, v in tx["data"].items())
            lines.append(f"  [{tx['index']}] {tx['start_time_ns']}ns -> "
                         f"{tx['end_time_ns']}ns ({tx['duration_ns']}ns) "
                         f"complete={tx['complete']}  {captured}")

        if ready:
            from . import analysis
            stalls = analysis.stall_windows(session, valid, ready, limit=args.max)
            payload["stalls"] = stalls
            payload["stall_count"] = len(stalls)
            waits = [s["wait_ns"] for s in stalls if s.get("wait_ns")]
            if stalls:
                lines.append(f"  {len(stalls)} wait window(s), longest "
                             f"{max(waits) if waits else None}ns, first at "
                             f"{stalls[0]['start_time_ns']}ns")

        if args.burst:
            from . import analysis
            payload["bursts"] = session.aggregate_bursts(txs)
            payload["stats"] = session.transaction_stats(txs)
            payload["burst_stats"] = analysis.burst_stats(payload["bursts"])
            bs = payload["burst_stats"]
            lines.append(f"  {bs['count']} bursts, beats min/avg/max = "
                         f"{bs.get('beats_min')}/{bs.get('beats_avg')}/{bs.get('beats_max')}, "
                         f"bytes total {bs.get('bytes_total')}")

        _emit(payload, "\n".join(lines), args.text)
    finally:
        session.unload()
    return 0


def cmd_x(args) -> int:
    """Where a signal (or every signal) holds X/Z instead of a known value."""
    from . import analysis

    session = _open(args)
    try:
        if args.all or not args.signal:
            payload = analysis.x_scan(session, limit=args.limit, max_signals=args.max)
            lines = [f"{payload['signals_with_x']} signal(s) held X/Z "
                     f"(scanned {payload['scanned_signals']})"]
            for hit in payload["hits"][: args.max]:
                first = hit["regions"][0]
                lines.append(f"  {hit['first_time_ns']:>10}ns  {hit['signal']}  "
                             f"({hit['region_count']} region(s), first value "
                             f"{first['value_at_start']})")
            if not payload["hits"]:
                lines = ["no signal ever held X/Z in this dump"]
        else:
            names = [session.resolve_signal(s) or s for s in args.signal]
            regions = []
            for name in names:
                regions.extend(analysis.x_regions(session, name, limit=args.limit))
            payload = {"signal": names, "count": len(regions), "regions": regions}
            lines = [f"{len(regions)} X/Z region(s)"] + [
                f"  {r['start_time_ns']}ns -> {r['end_time_ns']}ns "
                f"({r['duration_ns']}ns)  {r['signal']}  {r['value_at_start']}"
                for r in regions]
        _emit(payload, "\n".join(lines), args.text)
    finally:
        session.unload()
    return 0


def cmd_fsm(args) -> int:
    """The value sequence of a state register: state, entry time, dwell time."""
    from . import analysis

    session = _open(args)
    try:
        ignore = [v.strip() for v in (args.ignore or "").split(",") if v.strip()]
        payload = analysis.fsm_sequence(session, args.signal, limit=args.limit,
                                        ignore=ignore or ["x"])
        lines = [f"{payload['signal']} (w={payload['width']}): "
                 f"{payload['transitions']} transitions, states {payload['states_seen']}"]
        for step in payload["sequence"]:
            lines.append(f"  {step['entry_time_ns']:>10}ns  {step['state']:<6} "
                         f"dwell {step['dwell_ns']}ns")
        _emit(payload, "\n".join(lines), args.text)
    finally:
        session.unload()
    return 0


def cmd_axi(args) -> int:
    session = _open(args)
    try:
        if args.prefix:
            payload = session.analyze_axi_channel(args.prefix, max_n=args.max)
        else:
            payload = {}
            if args.channel in ("write", "all"):
                payload["write"] = session.analyze_axi_write(max_n=args.max)
            if args.channel in ("read", "all"):
                payload["read"] = session.analyze_axi_read(max_n=args.max)

        lines = []
        for chan in ("write", "read"):
            block = payload.get(chan)
            if not block:
                continue
            rows = block.get("transfers") or block.get("bursts") or []
            lines.append(f"{chan}: {len(rows)} transfers")
            for row in rows[: args.max]:
                total = row.get("latency_total_ns")
                lines.append(
                    f"  [{row.get('index')}] addr={row.get('addr')} "
                    f"len={row.get('aw_len', row.get('ar_len'))} beats={row.get('beat_count')} "
                    f"bytes={row.get('bytes')} total={total}ns complete={row.get('complete')}")
        _emit(payload, "\n".join(lines) or "(nothing to report)", args.text)
    finally:
        session.unload()
    return 0


def cmd_protocol(args) -> int:
    session = _open(args)
    try:
        if args.valid and args.ready:
            valid = session.resolve_signal(args.valid) or args.valid
            ready = session.resolve_signal(args.ready) or args.ready
            violations = session.check_valid_ready_protocol(valid, ready)
            payload = {"mode": "valid-ready", "valid": valid, "ready": ready,
                       "count": len(violations), "violations": violations[: args.limit]}
        else:
            violations = session.check_axi_protocol(args.channel)
            payload = {"mode": f"axi-{args.channel}", "count": len(violations),
                       "violations": violations[: args.limit]}
        text = f"{payload['count']} violation(s) in {payload['mode']}\n" + "\n".join(
            f"  {v.get('time_ns')}ns  {v.get('type')}  {v.get('description', '')}"
            for v in payload["violations"])
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_clock(args) -> int:
    session = _open(args)
    try:
        payload = session.analyze_clock(
            session.resolve_signal(args.signal) if args.signal else None)
        text = (f"{payload['signal']}\n"
                f"period {payload['period_ns']}ns  frequency {payload['frequency_mhz']}MHz  "
                f"duty {payload['duty_cycle_pct']}%\n"
                f"rising {payload['rising_edges']} falling {payload['falling_edges']}  "
                f"gated periods {payload['gated_periods']}  jitter {payload['max_jitter_ns']}ns")
        _emit(payload, text, args.text)
    finally:
        session.unload()
    return 0


def cmd_activity(args) -> int:
    session = _open(args)
    try:
        payload = session.signal_activity_stats(module=args.module, top_n=args.top)
        busiest = payload.get("most_active") or []
        lines = [f"{payload['total_signals']} signals, {payload['total_changes']} changes, "
                 f"{payload['dead_signal_count']} never changed"]
        for row in busiest[: args.top]:
            lines.append(f"  {row['changes']:>8}  {row['name']}")
        if payload.get("dead_signals"):
            lines.append("  never changed (first few): "
                         + ", ".join(payload["dead_signals"][:5]))
        _emit(payload, "\n".join(lines), args.text)
    finally:
        session.unload()
    return 0


def cmd_ascii(args) -> int:
    session = _open(args)
    try:
        names = [session.resolve_signal(s) or s for s in args.signal]
        info = session.info()
        start = coerce_time_to_ps(args.from_time) if args.from_time else 0
        end = coerce_time_to_ps(args.to_time) if args.to_time else info["max_time_ps"]
        drawing = session.render_ascii(names, start, end, width=args.width)
        payload = {"from_ns": _ns(start), "to_ns": _ns(end), "drawing": drawing}
        _emit(payload, drawing, args.text)  # a drawing is text; --text prints it bare
    finally:
        session.unload()
    return 0


def cmd_diff(args) -> int:
    if not args.other:
        session = _open(args)
        try:
            if not args.from_time or not args.to_time:
                raise ValueError("diff needs --other FILE, or --from/--to for a time diff")
            t1 = coerce_time_to_ps(args.from_time)
            t2 = coerce_time_to_ps(args.to_time)
            names = [session.resolve_signal(s) or s for s in args.signal] or None
            changes = session.value_diff_between_times(t1, t2, names)
            payload = {"from_ns": _ns(t1), "to_ns": _ns(t2), "changes": changes}
            text = f"{len(changes)} signals changed between {_ns(t1)}ns and {_ns(t2)}ns\n" + "\n".join(
                f"  {c['name']}  {_val(c.get('value_at_t1', {}))} -> {_val(c.get('value_at_t2', {}))}"
                f"  (first change at {c.get('first_change_time_ns')}ns)"
                for c in changes)
            _emit(payload, text, args.text)
        finally:
            session.unload()
        return 0

    left = _open(args)
    right = WaveformSession(args.other, use_cache=not args.no_cache,
                            backend=None if args.backend == "auto" else args.backend)
    try:
        payload = _compare_sessions(left, right, args.signal, args.limit, args.match)
        lines = [f"compared {payload['compared_signals']} common signals, "
                 f"{payload['divergences']} diverge"]
        for d in payload["details"]:
            lines.append(f"  {d['signal']}  first diff at {_ns(d['time_ps'])}ns: "
                         f"{d.get('left')} vs {d.get('right')}")
        _emit(payload, "\n".join(lines), args.text)
    finally:
        left.unload()
        right.unload()
    return 0


def _compare_sessions(left: WaveformSession, right: WaveformSession,
                      wanted: Optional[List[str]], limit: int,
                      pattern: Optional[str]) -> Dict[str, Any]:
    """First divergence per signal between two waveforms."""
    common = sorted(set(left.list_signals_names()) & set(right.list_signals_names()))
    if pattern:
        common = [n for n in common if pattern.lower() in n.lower()]
    if wanted:
        resolved = [left.resolve_signal(w) or w for w in wanted]
        keep = set(common)
        common = [n for n in resolved if n in keep]
    diffs: List[Dict[str, Any]] = []
    for name in common:
        first = left.first_divergence(name, right)
        if first:
            diffs.append(first)
            if len(diffs) >= limit:
                break
    return {"compared_signals": len(common), "divergences": len(diffs), "details": diffs}


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wf.py",
        description="Waveform debugging for agents: VCD/FSDB queries, AXI transactions, clocks.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="report the readers available on this machine")
    d.add_argument("--dump-api", action="store_true", help="dump the full NPI API surface")
    d.add_argument("--sample", help="also time opening this file")
    d.add_argument("--text", action="store_true", help="human-readable output instead of JSON")
    d.set_defaults(func=cmd_doctor)

    s = sub.add_parser("info", help="file summary: signals, time range, timescale")
    _add_common(s)
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("signals", help="list or search signals")
    _add_common(s)
    s.add_argument("--match", help="name pattern")
    s.add_argument("--mode", default="auto",
                   choices=["auto", "exact", "suffix", "contains", "regex"])
    s.add_argument("--module", help="restrict to a scope")
    s.add_argument("--limit", type=int, default=50, help="max rows (0 = all)")
    s.add_argument("--keep-constants", action="store_true",
                   help="keep parameters/constants when filtering by --match")
    s.set_defaults(func=cmd_signals)

    s = sub.add_parser("value", help="signal value at a time, or its full change list")
    _add_common(s)
    s.add_argument("--signal", nargs="+", required=True)
    s.add_argument("--at", nargs="*", help="times, e.g. 100ns 1.2us")
    s.add_argument("--all", action="store_true", help="return every change instead of a snapshot")
    s.add_argument("--limit", type=int, default=200, help="max changes per signal with --all")
    s.set_defaults(func=cmd_value)

    s = sub.add_parser("watch", help="changes of several signals around a trigger")
    _add_common(s)
    s.add_argument("--signal", nargs="+", required=True)
    s.add_argument("--trigger", help="signal whose change anchors the window")
    s.add_argument("--window", nargs="+", metavar=("START", "END"),
                   help="window as START END or START-END, e.g. 100ns 300ns")
    s.add_argument("--max", type=int, default=10)
    s.add_argument("--trigger-on", default="first", choices=["first", "any"])
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("edges", help="rising/falling edges of one signal")
    _add_common(s)
    s.add_argument("--signal", required=True)
    s.add_argument("--edge", default="both", choices=["both", "rising", "falling"])
    s.add_argument("--from", dest="from_time", help="window start, e.g. 100ns")
    s.add_argument("--to", dest="to_time", help="window end")
    s.add_argument("--window", nargs="+", metavar=("START", "END"),
                   help="window as START END or START-END")
    s.add_argument("--scan", type=int, default=20000, help="edges to scan before filtering")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_edges)

    s = sub.add_parser("transactions", help="ready/valid beats: start, end, duration, captured data")
    _add_common(s)
    s.add_argument("--valid", "--req", dest="valid", required=True,
                   help="request/valid signal (any name; also --req)")
    s.add_argument("--ready", "--ack", dest="ready",
                   help="accept/ready signal (any name; also --ack)")
    s.add_argument("--data", nargs="*", default=[])
    s.add_argument("--max", type=int, default=20)
    s.add_argument("--burst", action="store_true",
                   help="fold beats into bursts by the last-beat signal and add stats")
    s.set_defaults(func=cmd_transactions)

    s = sub.add_parser("x", help="where signals hold X/Z instead of a known value")
    _add_common(s)
    s.add_argument("--signal", nargs="*", help="signals to inspect; omit with --all")
    s.add_argument("--all", action="store_true", help="scan every signal in the dump")
    s.add_argument("--limit", type=int, default=20, help="regions kept per signal")
    s.add_argument("--max", type=int, default=50, help="max signals reported with --all")
    s.set_defaults(func=cmd_x)

    s = sub.add_parser("fsm", help="state register sequence with dwell times")
    _add_common(s)
    s.add_argument("--signal", required=True, help="state register (any width)")
    s.add_argument("--limit", type=int, default=200)
    s.add_argument("--ignore", default="x",
                   help="comma-separated state labels to skip (default: x)")
    s.set_defaults(func=cmd_fsm)

    s = sub.add_parser("axi", help="AXI channel analysis: AW+W+B / AR+R correlation")
    _add_common(s)
    s.add_argument("--channel", default="all", choices=["write", "read", "all"])
    s.add_argument("--prefix", help="analyze one channel by prefix, e.g. aw")
    s.add_argument("--max", type=int, default=50)
    s.set_defaults(func=cmd_axi)

    s = sub.add_parser("protocol", help="protocol checks: AXI channel rules or valid-ready handshake")
    _add_common(s)
    s.add_argument("--channel", default="write", choices=["write", "read"])
    s.add_argument("--valid")
    s.add_argument("--ready")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(func=cmd_protocol)

    s = sub.add_parser("clock", help="clock period, frequency, duty cycle, gating")
    _add_common(s)
    s.add_argument("--signal")
    s.set_defaults(func=cmd_clock)

    s = sub.add_parser("activity", help="signal activity ranking and dead-signal list")
    _add_common(s)
    s.add_argument("--module")
    s.add_argument("--top", type=int, default=20)
    s.set_defaults(func=cmd_activity)

    s = sub.add_parser("ascii", help="ASCII waveform sketch of a time window")
    _add_common(s)
    s.add_argument("--signal", nargs="+", required=True)
    s.add_argument("--from", dest="from_time")
    s.add_argument("--to", dest="to_time")
    s.add_argument("--width", type=int, default=100)
    s.set_defaults(func=cmd_ascii)

    s = sub.add_parser("diff", help="compare two waveforms, or one signal between two times")
    _add_common(s)
    s.add_argument("--other", help="second waveform file")
    s.add_argument("--signal", nargs="*", default=[])
    s.add_argument("--from", dest="from_time")
    s.add_argument("--to", dest="to_time")
    s.add_argument("--match", help="only compare signals containing this substring")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(func=cmd_diff)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        print(json.dumps({"error": "file_not_found", "detail": str(exc)}), file=sys.stderr)
        return 2
    except KeyError as exc:
        print(json.dumps({"error": "signal_not_found", "detail": str(exc)}), file=sys.stderr)
        return 2
    except ValueError as exc:
        # bad signal name, unparsable time, bad window: the caller's mistake
        print(json.dumps({"error": "bad_argument", "detail": str(exc)}), file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(json.dumps({"error": "runtime", "detail": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
