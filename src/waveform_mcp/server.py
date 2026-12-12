#!/usr/bin/env python3
"""
Optional MCP front end, for clients that speak MCP instead of running a CLI.

The primary interface in this project is the `wf.py` command line plus the
Skill that teaches an agent when to call which command — it needs no install
and works on an isolated network. This server exposes the same 13 questions
plus load/close, for agents that only know how to call MCP tools.

Both fronts sit on the same WaveformSession API, so behaviour cannot drift:
a query answered here returns exactly what `wf.py` returns.

Usage:
  python -m waveform_mcp.server          # stdio
  python src/waveform_mcp/server.py      # same, zero-install style
"""

import functools
import inspect
import json
import os
import sys
import traceback
from typing import Any, Dict, List, Optional

# Allow running this file directly from a checkout
_HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(_HERE))

from waveform_mcp.core import WaveformSession, coerce_time_to_ps  # noqa: E402

from mcp.server.mcpserver import MCPServer  # noqa: E402

server = MCPServer(
    name="waveform-debugger",
    title="Waveform Debugger",
    description=(
        "Read VCD/FSDB waveforms and answer protocol-level questions: signal "
        "values and edges, valid-ready transactions, AXI write/read correlation, "
        "clock and activity statistics, waveform diff."
    ),
    version="2.0.0",
)

# Waveform loaded once per session id, queried many times.
_sessions: Dict[str, WaveformSession] = {}
_active: Optional[str] = None


def _err(code: str, message: str) -> Dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _session(session_id: Optional[str] = None) -> WaveformSession:
    sid = session_id or _active
    if not sid or sid not in _sessions:
        raise RuntimeError(
            "no waveform loaded; call load_waveform(path) first"
            + (f" (unknown session {sid!r})" if sid else "")
        )
    return _sessions[sid]


def _resolve(sess: WaveformSession, name: str) -> str:
    return sess.resolve_signal(name) or name


def _guarded(fn):
    """Turn exceptions into structured error dicts instead of MCP faults.

    functools.wraps keeps the name/docstring, and copying __signature__ keeps
    the generated JSON schema identical to the undecorated function.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except KeyError as exc:
            return _err("signal_not_found", str(exc))
        except FileNotFoundError as exc:
            return _err("file_not_found", str(exc))
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller verbatim
            return _err("error", f"{type(exc).__name__}: {exc}")

    wrapper.__signature__ = inspect.signature(fn)
    return wrapper


# ---------------------------------------------------------------------------
# Session tools
# ---------------------------------------------------------------------------

@server.tool()
@_guarded
def load_waveform(path: str, session_id: Optional[str] = None,
                  backend: str = "auto", use_cache: bool = True) -> Dict[str, Any]:
    """Open a waveform file and keep it loaded for later queries.

    Args:
        path: .vcd file anywhere, or .fsdb on a machine with Verdi NPI.
        session_id: name for this session, so several waveforms can stay open
            (e.g. golden vs failing). Defaults to the file's base name.
        backend: "auto" | "vcd" | "npi" to force a reader.
        use_cache: reuse the pickle cache for VCD files (ignored for FSDB).
    """
    global _active
    prefer = None if backend == "auto" else backend
    sid = session_id or os.path.splitext(os.path.basename(path))[0]
    if sid in _sessions:
        _sessions[sid].unload()
    sess = WaveformSession(path, use_cache=use_cache, backend=prefer)
    _sessions[sid] = sess
    _active = sid
    info = sess.info()
    return {"session_id": sid, **info}


@server.tool()
@_guarded
def close_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Unload a waveform and free its memory; defaults to the active session."""
    global _active
    sid = session_id or _active
    if not sid or sid not in _sessions:
        return _err("no_session", f"unknown session {sid!r}")
    _sessions.pop(sid).unload()
    if _active == sid:
        _active = next(iter(_sessions), None)
    return {"closed": sid, "remaining": list(_sessions)}


@server.tool()
@_guarded
def check_environment(dump_api: bool = False) -> Dict[str, Any]:
    """Report which waveform readers this machine has (VCD always, NPI if Verdi)."""
    from waveform_mcp import backends

    report: Dict[str, Any] = {"backends": backends.availability_report()}
    report["npi_api"] = (backends.npi.api_report() if dump_api
                         else {"importable": backends.npi.available()})
    report["loaded_sessions"] = list(_sessions)
    return report


@server.tool()
@_guarded
def waveform_info(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Signal count, time range, timescale, backend and module list for a session."""
    sess = _session(session_id)
    payload = sess.info()
    payload["modules"] = sess.list_modules()[:200]
    return payload


# ---------------------------------------------------------------------------
# Query tools
# ---------------------------------------------------------------------------

@server.tool()
@_guarded
def list_signals(session_id: Optional[str] = None, match: Optional[str] = None,
            mode: str = "auto", module: Optional[str] = None,
            limit: int = 50, keep_constants: bool = False) -> Dict[str, Any]:
    """List or search signals, ranked by relevance when `match` is given.

    Args:
        match: name pattern; omit to list everything in a module.
        mode: auto | exact | suffix | contains | regex.
        keep_constants: when searching, keep parameters/constants (<=1 change).
    """
    sess = _session(session_id)
    if match:
        names = sess.search_signals(match, match_mode=mode,
                                    exclude_constants=not keep_constants)
        rows = [{"name": n, "width": sess.signal_width(n)} for n in names]
    else:
        rows = sess.list_signals(module=module)
    total = len(rows)
    return {"count": total, "returned": len(rows[:limit] if limit else rows),
            "signals": rows[:limit] if limit else rows}


@server.tool()
@_guarded
def read_values(session_id: Optional[str] = None, signals: Optional[List[str]] = None,
          at: Optional[List[str]] = None, all_changes: bool = False,
          limit: int = 200) -> Dict[str, Any]:
    """Signal values at given times, or the full change list of a signal.

    Args:
        signals: names or short names, e.g. ["wdata", "wstrb"].
        at: times like ["115ns", "1.2us"]; defaults to end of simulation.
        all_changes: return every change instead of a snapshot.
    """
    sess = _session(session_id)
    names = [_resolve(sess, s) for s in (signals or [])]
    if not names:
        return _err("bad_arguments", "pass at least one signal")
    if all_changes:
        return {"signals": [{"signal": n, "changes": sess.change_list(n, limit=limit)}
                            for n in names]}
    times = at or [f"{sess.info()['max_time_ns']}ns"]
    snaps = []
    for t in times:
        snap = sess.snapshot(coerce_time_to_ps(t), names)
        snap["requested_time"] = str(t)
        snaps.append(snap)
    return {"snapshots": snaps}


@server.tool()
@_guarded
def watch_signals(session_id: Optional[str] = None, signals: Optional[List[str]] = None,
          trigger: Optional[str] = None, window: Optional[List[str]] = None,
          max_events: int = 10, trigger_on: str = "first") -> Dict[str, Any]:
    """Changes of several signals around a trigger, in one view.

    Args:
        trigger: signal whose change anchors each window.
        window: [start, end] in ps or time strings, around the trigger.
        trigger_on: "first" (first signal only) or "any".
    """
    sess = _session(session_id)
    names = [_resolve(sess, s) for s in (signals or [])]
    tw = None
    if window and len(window) == 2:
        tw = (coerce_time_to_ps(window[0]), coerce_time_to_ps(window[1]))
    events = sess.watch_signals(
        names,
        trigger=_resolve(sess, trigger) if trigger else None,
        time_window=tw,
        max_events=max_events,
        trigger_on=trigger_on,
    )
    return {"count": len(events), "events": events}


@server.tool()
@_guarded
def find_edges(session_id: Optional[str] = None, signal: str = "",
          edge: str = "both", from_time: Optional[str] = None,
          to_time: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    """Rising/falling edges of one signal, optionally windowed.

    Args:
        edge: both | rising | falling.
        from_time / to_time: window bounds, ps or "100ns".
    """
    sess = _session(session_id)
    name = _resolve(sess, signal)
    found = sess.find_edges(name, edge=edge, max_n=20000)
    lo = coerce_time_to_ps(from_time) if from_time else None
    hi = coerce_time_to_ps(to_time) if to_time else None
    if lo is not None:
        found = [e for e in found if e["time_ps"] >= lo]
    if hi is not None:
        found = [e for e in found if e["time_ps"] <= hi]
    found = found[:limit]
    return {"signal": name, "count": len(found), "edges": found}


@server.tool()
@_guarded
def find_transactions(session_id: Optional[str] = None, valid: str = "",
                 data: Optional[List[str]] = None, ready: Optional[str] = None,
                 max_n: int = 20, burst: bool = False) -> Dict[str, Any]:
    """Valid-ready transactions: start, end, duration and captured data.

    Args:
        valid: handshake valid signal.
        ready: optional ready signal; when given, completion time is the
            handshake instant rather than valid dropping.
        data: signals to capture at completion.
        burst: also group beats into bursts (wlast) and add throughput stats.
    """
    sess = _session(session_id)
    v = _resolve(sess, valid)
    r = _resolve(sess, ready) if ready else None
    d = [_resolve(sess, s) for s in (data or [])]
    txs = sess.find_transactions(v, d, ready_signal=r, max_n=max_n)
    payload: Dict[str, Any] = {"valid": v, "ready": r, "count": len(txs),
                               "transactions": txs}
    if burst:
        payload["bursts"] = sess.aggregate_bursts(txs)
        payload["stats"] = sess.transaction_stats(txs)
    return payload


@server.tool()
@_guarded
def analyze_axi(session_id: Optional[str] = None, channel: str = "all",
        prefix: Optional[str] = None, max_n: int = 50) -> Dict[str, Any]:
    """AXI analysis with latency broken down per phase.

    Args:
        channel: write (AW+W+B), read (AR+R) or all.
        prefix: instead of a whole channel, analyze one channel by signal prefix
            such as "aw" or "w".
    """
    sess = _session(session_id)
    if prefix:
        return sess.analyze_axi_channel(prefix, max_n=max_n)
    out: Dict[str, Any] = {}
    if channel in ("write", "all"):
        out["write"] = sess.analyze_axi_write(max_n=max_n)
    if channel in ("read", "all"):
        out["read"] = sess.analyze_axi_read(max_n=max_n)
    return out


@server.tool()
@_guarded
def check_protocol(session_id: Optional[str] = None, channel: str = "write",
             valid: Optional[str] = None, ready: Optional[str] = None,
             limit: int = 20) -> Dict[str, Any]:
    """Protocol violations: AXI channel rules, or a plain valid-ready handshake.

    Args:
        channel: write | read, used when no valid/ready pair is given.
        valid, ready: when both given, check that handshake instead.
    """
    sess = _session(session_id)
    if valid and ready:
        v, r = _resolve(sess, valid), _resolve(sess, ready)
        found = sess.check_valid_ready_protocol(v, r)
        return {"mode": "valid-ready", "valid": v, "ready": r,
                "count": len(found), "violations": found[:limit]}
    found = sess.check_axi_protocol(channel)
    return {"mode": f"axi-{channel}", "count": len(found),
            "violations": found[:limit]}


@server.tool()
@_guarded
def analyze_clock(session_id: Optional[str] = None, signal: Optional[str] = None) -> Dict[str, Any]:
    """Clock period, frequency, duty cycle, jitter and gated periods."""
    sess = _session(session_id)
    return sess.analyze_clock(_resolve(sess, signal) if signal else None)


@server.tool()
@_guarded
def signal_activity(session_id: Optional[str] = None, module: Optional[str] = None,
             top_n: int = 20) -> Dict[str, Any]:
    """Signal activity ranking, plus signals that never change (candidates for dead logic)."""
    return _session(session_id).signal_activity_stats(module=module, top_n=top_n)


@server.tool()
@_guarded
def render_ascii_wave(session_id: Optional[str] = None, signals: Optional[List[str]] = None,
               from_time: Optional[str] = None, to_time: Optional[str] = None,
               width: int = 100) -> Dict[str, Any]:
    """ASCII waveform sketch of a time window, readable directly in chat."""
    sess = _session(session_id)
    names = [_resolve(sess, s) for s in (signals or [])]
    info_ = sess.info()
    start = coerce_time_to_ps(from_time) if from_time else 0
    end = coerce_time_to_ps(to_time) if to_time else info_["max_time_ps"]
    drawing = sess.render_ascii(names, start, end, width=width)
    return {"from_ns": start / 1000.0, "to_ns": end / 1000.0, "drawing": drawing}


@server.tool()
@_guarded
def diff_waveforms(session_id: Optional[str] = None, other: Optional[str] = None,
         signals: Optional[List[str]] = None, from_time: Optional[str] = None,
         to_time: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
    """Compare two waveforms, or one waveform between two times.

    Args:
        other: path of the second waveform; omit to do a time diff instead.
        from_time, to_time: times for the time-diff mode.
    """
    left = _session(session_id)
    if not other:
        if not from_time or not to_time:
            return _err("bad_arguments", "pass `other`, or `from_time` + `to_time`")
        t1, t2 = coerce_time_to_ps(from_time), coerce_time_to_ps(to_time)
        names = [_resolve(left, s) for s in (signals or [])] or None
        return {"from_ns": t1 / 1000.0, "to_ns": t2 / 1000.0,
                "changes": left.value_diff_between_times(t1, t2, names)}
    right = WaveformSession(other)
    try:
        common = sorted(set(left.list_signals_names()) & set(right.list_signals_names()))
        wanted = [_resolve(left, s) for s in (signals or [])]
        if wanted:
            keep = set(common)
            common = [n for n in wanted if n in keep]
        details = []
        for name in common:
            first = left.first_divergence(name, right)
            if first:
                details.append(first)
                if len(details) >= limit:
                    break
        return {"compared_signals": len(common), "divergences": len(details),
                "details": details}
    finally:
        right.unload()


def main() -> None:
    print("Waveform Debug MCP Server starting (stdio)...", file=sys.stderr)
    print(f"Python: {sys.version}", file=sys.stderr)
    try:
        server.run(transport="stdio")
    except KeyboardInterrupt:
        print("\nServer stopped by user", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"Server error: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
