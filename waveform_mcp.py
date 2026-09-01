#!/usr/bin/env python3
"""
Waveform Debug MCP Server — exposes VCD/FSDB waveform analysis tools to AI agents.

Built on MCP 2.x (MCPServer). Provides 25 structured tools for:
  - Waveform loading & session management
  - Signal browsing & search
  - Time queries (snapshot, watch, edge detection)
  - Transaction-level analysis (valid-ready extraction)
  - ASCII waveform rendering
  - Value validation & protocol checking

Usage as MCP stdio server:
  python waveform_mcp.py

Configuration in Claude Desktop / Cursor:
  {
    "mcpServers": {
      "waveform-debugger": {
        "command": "python",
        "args": ["D:\\path\\to\\waveform_mcp.py"]
      }
    }
  }
"""

import sys
import os
import traceback
from typing import List, Dict, Optional, Any

# Ensure local imports work regardless of CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from waveform_core import WaveformSession

from mcp.server.mcpserver import MCPServer

# ---------------------------------------------------------------------------
# Server instance
# ---------------------------------------------------------------------------

server = MCPServer(
    name="waveform-debugger",
    title="Waveform Debugger",
    description=(
        "VCD/FSDB waveform analysis tools for digital circuit debugging. "
        "Load a waveform once, then query signals, find transactions, "
        "render ASCII waveforms, and validate protocol compliance."
    ),
    version="1.1.0",
)

# Module-level session registry (stateful — parse once, query many times).
# Multiple waveforms can be loaded simultaneously under different session IDs,
# enabling cross-waveform comparison (e.g. golden vs actual).
_sessions: Dict[str, WaveformSession] = {}
_active_session_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Error handling helper
# ---------------------------------------------------------------------------

def _error_response(message: str, code: str = "error") -> Dict[str, Any]:
    """Standardized error response."""
    return {"error": {"code": code, "message": message}}


def _require_session(session_id: Optional[str] = None) -> WaveformSession:
    """Return the session for the given ID, or the active session if ID is None.

    Raises RuntimeError if no waveform is loaded.
    """
    sid = session_id if session_id is not None else _active_session_id
    if sid is None or sid not in _sessions:
        raise RuntimeError("No waveform loaded. Call load_waveform first.")
    return _sessions[sid]


def _safe_call(func, *args, **kwargs):
    """Wrap a call with error handling, returning standardized error dict."""
    try:
        return func(*args, **kwargs)
    except Exception as e:
        return _error_response(str(e), type(e).__name__)


# ---------------------------------------------------------------------------
# 1. Session management
# ---------------------------------------------------------------------------

@server.tool()
def load_waveform(path: str, use_cache: bool = True,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Load a VCD or FSDB waveform file and parse it into memory.

    This must be called before any other waveform tool. The parsed data
    is cached in the server session for fast subsequent queries.

    For FSDB files, requires Verdi's fsdb2vcd in PATH (auto-detected).

    Multiple waveforms can be loaded simultaneously by passing different
    session_id values (e.g. 'golden', 'actual'). Use switch_session to
    change the active session, or pass session_id to individual tools.

    Args:
        path: Absolute or relative path to .vcd or .fsdb file
        use_cache: Enable pickle cache for fast reload of large files (default: true)
        session_id: Optional session identifier for multi-waveform comparison.
                    Defaults to 'default' and becomes the active session.

    Returns:
        Waveform info including signal count, max time, timescale, and module list
    """
    global _active_session_id
    sid = session_id if session_id is not None else "default"
    try:
        # Close existing session with same ID if present
        if sid in _sessions:
            _sessions[sid].unload()
            del _sessions[sid]

        if not os.path.exists(path):
            return _error_response(f"File not found: {path}", "file_not_found")

        _sessions[sid] = WaveformSession(path, use_cache=use_cache)
        _active_session_id = sid
        info = _sessions[sid].info()
        info["session_id"] = sid
        info["active_sessions"] = list(_sessions.keys())
        return info
    except Exception as e:
        if sid in _sessions:
            del _sessions[sid]
        return _error_response(f"Failed to load waveform: {e}", "load_error")


@server.tool()
def list_sessions(session_id: Optional[str] = None) -> Dict[str, Any]:
    """List all loaded waveform sessions and the active session ID.

    Returns:
        {sessions: [{session_id, path, signal_count, max_time_ns}], active_session_id}
    """
    sessions = []
    for sid, sess in _sessions.items():
        try:
            info = sess.info()
            sessions.append({
                "session_id": sid,
                "path": sess._path,
                "signal_count": info.get("signal_count", 0),
                "max_time_ns": info.get("max_time_ns", 0),
            })
        except Exception:
            sessions.append({"session_id": sid, "path": sess._path, "error": "info failed"})
    return {"sessions": sessions, "active_session_id": _active_session_id}


@server.tool()
def switch_session(session_id: str) -> Dict[str, Any]:
    """Switch the active waveform session.

    After switching, all tools without an explicit session_id use this session.

    Args:
        session_id: Session ID to activate (must already be loaded)

    Returns:
        {status, active_session_id, session_info}
    """
    global _active_session_id
    if session_id not in _sessions:
        return _error_response(f"Session '{session_id}' not found. Active: {_active_session_id}", "session_not_found")
    _active_session_id = session_id
    info = _sessions[session_id].info()
    info["session_id"] = session_id
    return {"status": "switched", "active_session_id": session_id, "session": info}


@server.tool()
def close_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Close a waveform session and free its memory.

    Args:
        session_id: Session to close. Defaults to the active session.

    Returns:
        {status, closed_session_id, remaining_sessions}
    """
    global _active_session_id
    sid = session_id if session_id is not None else _active_session_id
    if sid is None or sid not in _sessions:
        return _error_response(f"No session to close", "no_session")
    _sessions[sid].unload()
    del _sessions[sid]
    # If we closed the active session, pick another one or clear
    if _active_session_id == sid:
        _active_session_id = next(iter(_sessions)) if _sessions else None
    return {
        "status": "closed",
        "closed_session_id": sid,
        "active_session_id": _active_session_id,
        "remaining_sessions": list(_sessions.keys()),
    }


@server.tool()
def get_waveform_info(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Get basic information about the currently loaded waveform.

    Returns signal count, module count, max simulation time, timescale,
    and the list of module hierarchy paths.

    Args:
        session_id: Optional session ID (defaults to active session)
    """
    return _safe_call(lambda: _require_session(session_id).info())


@server.tool()
def unload_waveform(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Unload all waveform sessions and free memory.

    Call this when done debugging to release resources, especially
    important for large waveform files.
    """
    global _active_session_id
    try:
        for sess in _sessions.values():
            sess.unload()
        _sessions.clear()
        _active_session_id = None
        return {"status": "unloaded", "message": "All waveform sessions unloaded, memory freed"}
    except Exception as e:
        return _error_response(str(e))


# ---------------------------------------------------------------------------
# 2. Signal browsing & search
# ---------------------------------------------------------------------------

@server.tool()
def set_alias(alias: str, signal_name: str,
              session_id: Optional[str] = None) -> Dict[str, Any]:
    """Define a short alias for a long hierarchical signal path.

    After setting, the alias can be used anywhere a signal name is expected
    (snapshot, watch, render, find_transactions, etc.). Useful for long paths
    like 'tb.dut.u_memory.wdata[31:0]' -> alias 'wdata'.

    Args:
        alias: Short name to use as alias
        signal_name: Full or resolvable signal name to alias
        session_id: Optional session ID (defaults to active session)

    Returns:
        {alias, resolved_full_name, success}
    """
    return _safe_call(lambda: _require_session(session_id).set_alias(alias, signal_name))


@server.tool()
def list_aliases(session_id: Optional[str] = None) -> Dict[str, Any]:
    """List all user-defined signal aliases.

    Args:
        session_id: Optional session ID (defaults to active session)

    Returns:
        {aliases: {alias: full_signal_name}}
    """
    return _safe_call(lambda: {"aliases": _require_session(session_id).list_aliases()})


@server.tool()
def remove_alias(alias: str,
                 session_id: Optional[str] = None) -> Dict[str, Any]:
    """Remove a user-defined signal alias.

    Args:
        alias: Alias name to remove
        session_id: Optional session ID (defaults to active session)

    Returns:
        {alias, removed}
    """
    return _safe_call(lambda: _require_session(session_id).remove_alias(alias))


@server.tool()
def list_modules(session_id: Optional[str] = None) -> Dict[str, Any]:
    """List all module hierarchy paths in the loaded waveform.

    Returns the full module tree, e.g. ["tb", "tb.dut", "tb.dut.core"].
    Use with list_signals to browse signals by module.

    Args:
        session_id: Optional session ID (defaults to active session)
    """
    return _safe_call(lambda: {"modules": _require_session(session_id).list_modules()})


@server.tool()
def list_signals(module: Optional[str] = None,
                 pattern: Optional[str] = None,
                 session_id: Optional[str] = None) -> Dict[str, Any]:
    """List signals in the waveform, optionally filtered by module and/or name pattern.

    Args:
        module: Filter by module path (e.g. "tb.dut"). Shows signals in this module and submodules.
        pattern: Filter by case-insensitive substring match on signal name.
        session_id: Optional session ID (defaults to active session)

    Returns:
        List of signals with name, bit width, change count, and parent module.
    """
    return _safe_call(lambda: {
        "signals": _require_session(session_id).list_signals(module=module, pattern=pattern)
    })


@server.tool()
def search_signals(pattern: str, match_mode: str = "auto",
                   exclude_constants: bool = False,
                   session_id: Optional[str] = None) -> Dict[str, Any]:
    """Search for signals by name pattern.

    This is the primary way to find signals when you don't know the exact
    hierarchical path. Short names like "valid" or "wdata" will be resolved
    to their full paths like "tb.dut.valid_out" or "tb.wdata[31:0]".

    In "auto" mode, results are ranked by relevance:
      exact match > base name match > suffix match > path component > substring
    Signals with more changes rank higher (filters out parameters/constants).

    Args:
        pattern: Search pattern (signal name, substring, or regex)
        match_mode: How to match:
          - "auto": ranked relevance search (recommended, supports [31:0] suffixes)
          - "exact": exact full path match
          - "suffix": signal base name ends with pattern (supports bit-select suffixes)
          - "contains": case-insensitive substring match
          - "regex": regular expression match
        exclude_constants: If true, filter out signals with <=1 change (parameters, constants)
        session_id: Optional session ID (defaults to active session)

    Returns:
        List of matching signal full paths, sorted by relevance (best first).
    """
    return _safe_call(lambda: {
        "matches": _require_session(session_id).search_signals(
            pattern, match_mode=match_mode, exclude_constants=exclude_constants
        ),
        "pattern": pattern,
        "match_mode": match_mode,
        "exclude_constants": exclude_constants,
    })


# ---------------------------------------------------------------------------
# 3. Time queries
# ---------------------------------------------------------------------------

@server.tool()
def snapshot(time_ps, signals: List[str],
             session_id: Optional[str] = None) -> Dict[str, Any]:
    """Get signal values at a specific point in time.

    This is the most basic query: "what are the values of these signals at time X?"
    Values are returned in binary, hex, and decimal formats.

    Args:
        time_ps: Time in picoseconds (int), or a time string like '100ns'/'1.5us'.
        signals: List of signal names (short names auto-resolved to full paths)
        session_id: Optional session ID (defaults to active session)

    Returns:
        Time point and signal values in bin/hex/dec format.
    """
    return _safe_call(lambda: _require_session(session_id).snapshot(time_ps, signals))


@server.tool()
def watch_signals(signals: List[str],
                  trigger: Optional[str] = None,
                  time_window=None,
                  max_events: int = 10,
                  trigger_on: str = "first",
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Track signal values over time with optional trigger and time window.

    Three modes:
      1. With trigger: report values only on rising edge (0->1) of trigger signal
      2. With time_window [start, end]: report all changes within the window
      3. Neither: report every change of the first signal in the list

    Use trigger_on="any" to report when ANY watched signal changes (not just
    the first one). Each event includes a "triggered_by" field showing which
    signal caused the event.

    This is useful for observing how signals evolve across multiple clock cycles
    or transactions.

    Args:
        signals: Signal names to watch (short names auto-resolved)
        trigger: Optional trigger signal name — only report on its rising edge
        time_window: Optional [start, end] time range; each may be int (ps) or '100ns'/'1.5us'
        max_events: Maximum number of events to return (default: 10)
        trigger_on: "first" (default) or "any" — which signal's changes trigger events
        session_id: Optional session ID (defaults to active session)

    Returns:
        List of events, each with time and all watched signal values.
    """
    def _watch():
        events = _require_session(session_id).watch_signals(
            signals, trigger=trigger, time_window=time_window,
            max_events=max_events, trigger_on=trigger_on
        )
        return {"events": events, "count": len(events)}

    return _safe_call(_watch)


@server.tool()
def next_edge(signal: str, from_time, edge: str = "rising",
              session_id: Optional[str] = None) -> Dict[str, Any]:
    """Find the next signal edge after a given time.

    Useful for navigation: "I'm at time 95ns, when does valid go high next?"

    Args:
        signal: Signal name (short name auto-resolved)
        from_time: Start searching from this time (int ps, or '100ns'/'1.5us'), exclusive
        edge: "rising" (0->1), "falling" (1->0), or "both"
        session_id: Optional session ID (defaults to active session)

    Returns:
        Edge event with time, edge type, and from/to values, or null if none found.
    """
    return _safe_call(lambda: {
        "edge": _require_session(session_id).next_edge(signal, from_time, edge=edge),
        "signal": signal,
        "from_time": from_time,
    })


@server.tool()
def prev_edge(signal: str, from_time, edge: str = "rising",
              session_id: Optional[str] = None) -> Dict[str, Any]:
    """Find the previous signal edge before a given time.

    Args:
        signal: Signal name (short name auto-resolved)
        from_time: Search before this time (int ps, or '100ns'/'1.5us'), exclusive
        edge: "rising" (0->1), "falling" (1->0), or "both"
        session_id: Optional session ID (defaults to active session)

    Returns:
        Edge event with time, edge type, and from/to values, or null if none found.
    """
    return _safe_call(lambda: {
        "edge": _require_session(session_id).prev_edge(signal, from_time, edge=edge),
        "signal": signal,
        "from_time": from_time,
    })


@server.tool()
def find_edges(signal: str, edge: str = "both", max_n: int = 100,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Find all edges of a signal throughout the entire simulation.

    Args:
        signal: Signal name (short name auto-resolved)
        edge: "rising", "falling", or "both" (default: both)
        max_n: Maximum number of edges to return (default: 100)

    Returns:
        List of edge events with time, type, and from/to values.
    """
    return _safe_call(lambda: {
        "edges": _require_session(session_id).find_edges(signal, edge=edge, max_n=max_n),
        "signal": signal,
        "edge_type": edge,
    })


# ---------------------------------------------------------------------------
# 4. Transaction-level analysis
# ---------------------------------------------------------------------------

@server.tool()
def find_transactions(valid_signal: str,
                      data_signals: List[str],
                      ready_signal: Optional[str] = None,
                      max_n: int = 10,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Find valid-ready transactions and extract data values for each.

    This is the most powerful tool for pipeline debugging. It automatically
    identifies each transaction (when valid rises), captures the data signals
    at that moment, and tracks when (or if) ready responds.

    Typical usage for a dot-product pipeline:
      find_transactions(
        valid_signal="valid_out",
        data_signals=["result", "mode", "overflow"],
        ready_signal="ready_in",
        max_n=5
      )

    Args:
        valid_signal: Name of the valid signal that marks transaction start
        data_signals: Names of data signals to capture at each transaction start
        ready_signal: Optional ready signal name — used to determine transaction completion
        max_n: Maximum number of transactions to return (default: 10)

    Returns:
        List of transactions with index, start/end time, duration, captured data,
        and completion status.
    """
    return _safe_call(lambda: {
        "transactions": _require_session(session_id).find_transactions(
            valid_signal, data_signals, ready_signal=ready_signal, max_n=max_n
        ),
        "valid_signal": valid_signal,
        "ready_signal": ready_signal,
    })


@server.tool()
def analyze_axi_channel(channel_prefix: str, max_n: int = 100,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """One-call AXI channel analysis: auto-detect signals, extract transactions,
    aggregate bursts (W channel), and compute statistics.

    Instead of manually specifying valid/ready/data signals, just give the channel
    prefix ('aw', 'w', 'b', 'ar', or 'r') and the tool finds all related signals,
    extracts handshakes, groups W beats into bursts by wlast, and reports
    throughput, gap, and duration statistics.

    Args:
        channel_prefix: AXI channel prefix — 'aw', 'w', 'b', 'ar', or 'r'
        max_n: Maximum transactions to extract (default: 100)

    Returns:
        {channel, signals_found, transactions, bursts? (W only), stats}
    """
    return _safe_call(lambda: _require_session(session_id).analyze_axi_channel(
        channel_prefix, max_n=max_n
    ))


@server.tool()
def get_transaction_stats(valid_signal: str,
                           data_signals: List[str],
                           ready_signal: Optional[str] = None,
                           max_n: int = 100,
                           bytes_field: Optional[str] = None,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Extract transactions and compute cross-transaction statistics in one call.

    Reports count, complete/incomplete breakdown, duration min/avg/max, gap
    min/avg/max between consecutive transactions, total time, and (if a
    byte-enable field is given) total bytes and throughput in Mbps.

    Args:
        valid_signal: Name of the valid signal
        data_signals: Names of data signals to capture
        ready_signal: Optional ready signal name
        max_n: Maximum transactions to analyze (default: 100)
        bytes_field: Name of the byte-enable data field (e.g. 'wstrb') for throughput

    Returns:
        {count, complete_count, incomplete_count, duration_*, gap_*, total_time_ns,
         total_bytes?, throughput_mbps?}
    """
    def _stats():
        sess = _require_session(session_id)
        txs = sess.find_transactions(
            valid_signal, data_signals, ready_signal=ready_signal, max_n=max_n
        )
        return sess.transaction_stats(txs, bytes_field=bytes_field)
    return _safe_call(_stats)


@server.tool()
def compare_transaction_fields(transactions: List[Dict[str, Any]],
                               expected_field: str,
                               actual_field: str,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Compare two data fields across all transactions and find mismatches.

    Use this after find_transactions to automatically check if actual results
    match expected values. For example, compare "expected_result" vs "result"
    across all transactions.

    Args:
        transactions: Transaction list returned by find_transactions
        expected_field: Name of the data field containing expected values
        actual_field: Name of the data field containing actual values

    Returns:
        List of mismatched transactions with expected and actual values.
    """
    return _safe_call(lambda: {
        "mismatches": _require_session(session_id).compare_transaction_fields(
            transactions, expected_field, actual_field
        ),
        "expected_field": expected_field,
        "actual_field": actual_field,
    })


# ---------------------------------------------------------------------------
# 5. Visualization
# ---------------------------------------------------------------------------

@server.tool()
def render_ascii_waveform(signals: List[str],
                          time_start,
                          time_end,
                          width: int = 80,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Render an ASCII waveform diagram for the given signals and time range.

    Single-bit signals are rendered as ___/‾‾‾\\___ style waveforms.
    Multi-bit buses show value changes with hex labels.

    This lets you "see" the waveform directly in the conversation without
    opening a waveform viewer. Great for quick timing checks.

    Args:
        signals: List of signal names to render (short names auto-resolved)
        time_start: Start time (int ps, or '100ns'/'1.5us')
        time_end: End time (int ps, or '100ns'/'1.5us')
        width: Character width of the waveform (default: 80, max: 200)

    Returns:
        ASCII waveform string with time scale and signal labels.
    """
    # Clamp width to reasonable range
    width = max(40, min(width, 200))
    result = _safe_call(lambda: _require_session(session_id).render_ascii(
        signals, time_start, time_end, width=width
    ))
    if isinstance(result, dict) and "error" in result:
        return result
    return {
        "waveform": result,
        "signals": signals,
        "time_start_ps": time_start,
        "time_end_ps": time_end,
        "width": width,
    }


# ---------------------------------------------------------------------------
# 6. Validation & checking
# ---------------------------------------------------------------------------

@server.tool()
def check_signal_value(signal: str, expected_value: str, at_time,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Check if a signal equals an expected value at a specific time.

    Expected value can be in binary ("1010"), hex ("0xA"), or decimal ("10").
    Automatically normalizes to the signal's bit width for comparison.

    Args:
        signal: Signal name (short name auto-resolved)
        expected_value: Expected value (bin, hex with 0x, or decimal)
        at_time: Time to check (int ps, or '100ns'/'1.5us')

    Returns:
        Comparison result with expected, actual, and match status.
    """
    return _safe_call(lambda: _require_session(session_id).check_signal_value(
        signal, expected_value, at_time
    ))


@server.tool()
def find_signal_mismatch(signal_a: str,
                         signal_b: str,
                         time_window=None,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Find all times when two signals have different values.

    Useful for comparing two signals that should be identical (e.g., a signal
    before and after a pipeline stage, or expected vs actual output).

    Args:
        signal_a: First signal name (short name auto-resolved)
        signal_b: Second signal name (short name auto-resolved)
        time_window: Optional [start, end] range; each may be int (ps) or '100ns'/'1.5us'

    Returns:
        List of mismatch events with time and both signal values.
    """
    return _safe_call(lambda: {
        "mismatches": _require_session(session_id).find_signal_mismatch(
            signal_a, signal_b, time_window=time_window
        ),
        "signal_a": signal_a,
        "signal_b": signal_b,
    })


@server.tool()
def check_valid_ready_protocol(valid_signal: str,
                                ready_signal: str,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """Check valid-ready handshake protocol compliance.

    Detects common protocol violations:
      - Incomplete transactions: valid deasserted before ready responded
      - Unknown values: X/Z on valid or ready during active transaction
      - Data instability (when valid changes while ready is asserted)

    Args:
        valid_signal: Name of the valid signal
        ready_signal: Name of the ready signal

    Returns:
        List of protocol violations with time, type, and description.
    """
    return _safe_call(lambda: {
        "violations": _require_session(session_id).check_valid_ready_protocol(
            valid_signal, ready_signal
        ),
        "valid_signal": valid_signal,
        "ready_signal": ready_signal,
    })


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main():
    """Run the MCP server over stdio transport."""
    # Log to stderr so it doesn't pollute the JSON-RPC stdout stream
    print("Waveform Debug MCP Server starting (stdio)...", file=sys.stderr)
    print(f"Python: {sys.version}", file=sys.stderr)

    try:
        server.run(transport="stdio")
    except KeyboardInterrupt:
        print("\nServer stopped by user", file=sys.stderr)
    except Exception as e:
        print(f"Server error: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
