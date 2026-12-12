"""Design-agnostic analysis: unknown values, state sequences, transition rates.

Everything here works on any dump: no protocol knowledge, no signal naming
convention. It answers the questions that come up regardless of what the design
is — "where did X appear", "what sequence did this state register walk", "how
long does it dwell".

`core.WaveformSession` owns parsing and the per-signal change lists; this module
only adds views on top, so it stays small and testable on its own.
"""

from typing import Any, Dict, List, Optional, Sequence, Tuple

UNKNOWN_CHARS = ("x", "X", "z", "Z")


def _is_unknown(bits: str) -> bool:
    return any(ch in bits for ch in UNKNOWN_CHARS)


def _unknown_mask(bits: str) -> str:
    """Mark unknown positions: '1x0z' -> '..x x' style summary for display."""
    return "".join(ch if ch in UNKNOWN_CHARS else "." for ch in bits)


def _raw_changes(session, full: str):
    """Raw change records for a signal, or None when the session hides them.

    The formatted view (`change_list`) builds one dict per change, which is the
    right shape for printing but wasteful when a call only needs to look at
    values — scanning every signal of a full dump that way costs seconds. The
    parsed objects carry `.time` / `.value` directly, so whole-dump scans read
    them in place and fall back to the formatted view only for sessions that
    keep their data elsewhere (e.g. an FSDB handle held by Verdi).
    """
    getter = getattr(session, "_ensure_loaded", None)
    if getter is None:
        return None
    try:
        vcd = getter()
    except Exception:
        return None
    return getattr(vcd, "signals", {}).get(full)


def _has_unknown(changes) -> bool:
    for change in changes:
        value = change.value
        if "x" in value or "z" in value or "X" in value or "Z" in value:
            return True
    return False


def _regions_from_raw(full: str, changes, end_of_dump: int,
                      limit: int) -> List[Dict[str, Any]]:
    regions: List[Dict[str, Any]] = []
    start: Optional[int] = None
    start_value = ""
    for change in changes:
        bits = change.value
        if _is_unknown(bits):
            if start is None:
                start = change.time
                start_value = bits
        elif start is not None:
            regions.append({
                "signal": full,
                "start_time_ps": start,
                "start_time_ns": start / 1000.0,
                "end_time_ps": change.time,
                "end_time_ns": change.time / 1000.0,
                "duration_ns": (change.time - start) / 1000.0,
                "value_at_start": start_value,
                "resolved_to": bits,
            })
            start = None
            start_value = ""
            if len(regions) >= limit:
                return regions
    if start is not None:
        regions.append({
            "signal": full,
            "start_time_ps": start,
            "start_time_ns": start / 1000.0,
            "end_time_ps": end_of_dump,
            "end_time_ns": end_of_dump / 1000.0,
            "duration_ns": (end_of_dump - start) / 1000.0,
            "value_at_start": start_value,
            "resolved_to": None,
        })
    return regions


def x_regions(session, name: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Intervals where a signal holds X/Z instead of a known value.

    A region starts at the change that introduced the unknown value and ends at
    the next change that resolves it; a trailing region is marked unfinished
    with end_time = end of dump.
    """
    full = session.resolve_signal(name) or name
    end_of_dump = session.info()["max_time_ps"]

    raw = _raw_changes(session, full)
    if raw is not None:
        return _regions_from_raw(full, raw, end_of_dump, limit)

    changes = session.change_list(full)
    regions: List[Dict[str, Any]] = []
    start: Optional[int] = None
    start_value = ""
    for change in changes:
        bits = change.get("bin") or ""
        if _is_unknown(bits):
            if start is None:
                start = change["time_ps"]
                start_value = bits
        elif start is not None:
            regions.append({
                "signal": full,
                "start_time_ps": start,
                "start_time_ns": start / 1000.0,
                "end_time_ps": change["time_ps"],
                "end_time_ns": change["time_ps"] / 1000.0,
                "duration_ns": (change["time_ps"] - start) / 1000.0,
                "value_at_start": start_value,
                "resolved_to": bits,
            })
            start = None
            start_value = ""
            if len(regions) >= limit:
                break
    else:
        if start is not None:
            regions.append({
                "signal": full,
                "start_time_ps": start,
                "start_time_ns": start / 1000.0,
                "end_time_ps": end_of_dump,
                "end_time_ns": end_of_dump / 1000.0,
                "duration_ns": (end_of_dump - start) / 1000.0,
                "value_at_start": start_value,
                "resolved_to": None,
            })
    return regions


def x_scan(session, limit: int = 5, max_signals: int = 200) -> Dict[str, Any]:
    """Which signals ever hold X/Z, and when each first does.

    Scans every signal, so it is the expensive call; `limit` caps the regions
    kept per signal and `max_signals` caps how many signals are reported.
    """
    hits: List[Dict[str, Any]] = []
    scanned = 0
    end_of_dump = session.info()["max_time_ps"]
    for name in session.list_signals_names():
        scanned += 1
        full = session.resolve_signal(name) or name
        raw = _raw_changes(session, full)
        if raw is not None:
            # Skip the region walk entirely for the common case of a clean
            # signal: one linear read, no dict building.
            if not _has_unknown(raw):
                continue
            regions = _regions_from_raw(full, raw, end_of_dump, limit)
        else:
            regions = x_regions(session, full, limit=limit)
        if regions:
            hits.append({
                "signal": name,
                "first_time_ps": regions[0]["start_time_ps"],
                "first_time_ns": regions[0]["start_time_ns"],
                "region_count": len(regions),
                "resolved": any(r["resolved_to"] is not None for r in regions),
                "regions": regions,
            })
            if len(hits) >= max_signals:
                break
    hits.sort(key=lambda h: h["first_time_ps"])
    return {"scanned_signals": scanned, "signals_with_x": len(hits), "hits": hits}


def fsm_sequence(session, name: str, limit: int = 200,
                 ignore: Sequence[str] = ("x",)) -> Dict[str, Any]:
    """The value sequence of a state register: state, entry time, dwell time.

    Works for any width; consecutive identical values are collapsed, and values
    listed in `ignore` (e.g. an all-X reset value) are skipped rather than being
    reported as a state.
    """
    full = session.resolve_signal(name) or name
    changes = session.change_list(full)
    width = session.signal_width(full) or 0
    skip = set(ignore or ())

    def label(bits: str) -> str:
        if _is_unknown(bits):
            return "x"
        if width and width <= 8:
            return str(int(bits, 2)) if bits else "0"
        return "0x" + format(int(bits, 2), "X") if bits else "0x0"

    steps: List[Dict[str, Any]] = []
    end_of_dump = session.info()["max_time_ps"]
    for index, change in enumerate(changes):
        bits = change.get("bin") or ""
        value = label(bits)
        if value in skip or (steps and steps[-1]["state"] == value):
            continue
        next_time = changes[index + 1]["time_ps"] if index + 1 < len(changes) else end_of_dump
        steps.append({
            "state": value,
            "raw": bits,
            "entry_time_ps": change["time_ps"],
            "entry_time_ns": change["time_ps"] / 1000.0,
            "dwell_ns": (next_time - change["time_ps"]) / 1000.0,
        })
        if len(steps) >= limit:
            break

    counts: Dict[str, int] = {}
    for step in steps:
        counts[step["state"]] = counts.get(step["state"], 0) + 1
    return {
        "signal": full,
        "width": width,
        "states_seen": sorted(counts, key=lambda s: -counts[s]),
        "transitions": len(steps),
        "sequence": steps,
    }


def toggling_signals(session, module: Optional[str] = None) -> List[str]:
    """Signals with more than one change — i.e. real wires, not parameters."""
    names = session.list_signals(module=module) if module else session.list_signals_names()
    out = []
    for name in names:
        count = session._change_count(name) if hasattr(session, "_change_count") else None
        if count is None or count > 1:
            out.append(name)
    return out


def burst_stats(bursts: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Length and byte statistics over folded bursts (not over beats)."""
    lengths = [b.get("beat_count") or 0 for b in bursts]
    byte_counts = [b.get("bytes") or 0 for b in bursts]
    if not lengths:
        return {"count": 0}
    return {
        "count": len(bursts),
        "complete": sum(1 for b in bursts if b.get("complete")),
        "beats_min": min(lengths),
        "beats_avg": round(sum(lengths) / len(lengths), 2),
        "beats_max": max(lengths),
        "bytes_total": sum(byte_counts),
        "bytes_avg": round(sum(byte_counts) / len(byte_counts), 2),
    }


def stall_windows(session, req: str, ack: str, limit: int = 100) -> List[Dict[str, Any]]:
    """Intervals where the request is up but not yet acknowledged.

    A wait starts when req is high and ack is not, and ends at whichever comes
    first: ack rising (accepted) or req dropping (withdrawn). This is the part
    of a handshake that explains a stalled pipeline, and it needs no protocol
    knowledge — any request/acknowledge pair works.
    """
    events: List[Tuple[int, int, str]] = []
    events.extend((c["time_ps"], 0, c.get("bin")) for c in session.change_list(req))
    events.extend((c["time_ps"], 1, c.get("bin")) for c in session.change_list(ack))
    events.sort(key=lambda e: (e[0], e[1]))  # req before ack at the same instant

    stalls: List[Dict[str, Any]] = []
    cur_req = "0"
    cur_ack = "0"
    wait_start: Optional[int] = None
    for time_ps, kind, value in events:
        if kind == 0:
            cur_req = value
        else:
            cur_ack = value
        waiting = cur_req == "1" and cur_ack != "1"
        if waiting and wait_start is None:
            wait_start = time_ps
        elif not waiting and wait_start is not None:
            stalls.append({
                "start_time_ns": wait_start / 1000.0,
                "end_time_ns": time_ps / 1000.0,
                "wait_ns": (time_ps - wait_start) / 1000.0,
            })
            wait_start = None
            if len(stalls) >= limit:
                return stalls
    if wait_start is not None:
        stalls.append({"start_time_ns": wait_start / 1000.0,
                       "end_time_ns": None, "wait_ns": None})
    return stalls


def handshake_beats(session, valid: str, ready: Optional[str] = None,
                    data: Optional[Sequence[str]] = None,
                    max_n: int = 20) -> Dict[str, Any]:
    """Generic ready/valid (or req/ack) view: beats, stalls, and captured data.

    The names carry no protocol meaning; pass the request and acknowledge signal
    of whatever interface is under debug. `stalls` lists the cycles where the
    request waited, which is usually the interesting part for a hang.
    """
    v = session.resolve_signal(valid) or valid
    r = (session.resolve_signal(ready) or ready) if ready else None
    fields = [session.resolve_signal(d) or d for d in (data or [])]
    beats = session.find_transactions(v, fields, ready_signal=r, max_n=max_n)

    stalls: List[Dict[str, Any]] = []
    if r:
        stalls = stall_windows(session, v, r, limit=max_n)

    return {
        "req": v,
        "ack": r,
        "beats": len(beats),
        "transactions": beats,
        "stalls": stalls[:max_n],
        "stall_count": len(stalls),
    }


def _value_at(changes: List[Dict[str, Any]], time_ps: int) -> Optional[str]:
    """Value held at a time, walking a sorted change list."""
    value: Optional[str] = None
    for change in changes:
        if change["time_ps"] > time_ps:
            break
        value = change.get("bin")
    return value
