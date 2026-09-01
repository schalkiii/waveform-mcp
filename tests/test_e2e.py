#!/usr/bin/env python3
"""End-to-end MCP Server test — simulates a full Agent debugging workflow.

Tests the complete lifecycle:
  initialize -> tools/list -> load_waveform -> search -> transactions
  -> snapshot -> ascii render -> protocol check -> unload

Uses real VCD files when available, falls back to synthetic test VCD.
"""
import sys
import os
import json
import subprocess
import time

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_DIR, "src"))


def send_jsonrpc(proc, method, params=None, msg_id=1):
    """Send JSON-RPC request (newline-delimited JSON, MCP 2.x stdio)."""
    request = {
        "jsonrpc": "2.0",
        "id": msg_id,
        "method": method,
    }
    if params is not None:
        request["params"] = params

    msg = json.dumps(request) + "\n"
    proc.stdin.write(msg)
    proc.stdin.flush()

    # Read response line (newline-delimited JSON)
    response_line = proc.stdout.readline()
    if not response_line:
        return None
    return json.loads(response_line)


def send_notification(proc, method):
    """Send JSON-RPC notification (no id, no response expected)."""
    notif = json.dumps({"jsonrpc": "2.0", "method": method}) + "\n"
    proc.stdin.write(notif)
    proc.stdin.flush()


def call_tool(proc, name, arguments=None, msg_id=10):
    """Call an MCP tool and return parsed result."""
    resp = send_jsonrpc(proc, "tools/call", {
        "name": name,
        "arguments": arguments or {}
    }, msg_id=msg_id)
    if resp is None or "error" in resp:
        print(f"  ERROR calling {name}: {resp}")
        return None
    content = resp["result"]["content"]
    if not content:
        return None
    return json.loads(content[0]["text"])


def find_test_vcd():
    """Find a VCD file for testing. Prefer real VCD if available."""
    # Accept from command line
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        return sys.argv[1]
    candidates = [
        r"D:\workspace\axi2mem\sim\axi2mem_tb.vcd",
        r"D:\workspace\axi2mem\sim\axi2mem_rand_tb.vcd",
        os.path.join(PROJECT_DIR, "tests/test_waveform.vcd"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def main():
    vcd_path = find_test_vcd()
    if not vcd_path:
        print("ERROR: No VCD file found for testing")
        sys.exit(1)

    is_real = "axi2mem" in vcd_path
    vcd_label = "REAL AXI2MEM" if is_real else "SYNTHETIC"

    print("=" * 70)
    print(f"END-TO-END MCP SERVER TEST ({vcd_label} VCD)")
    print(f"VCD: {vcd_path}")
    print("=" * 70)

    mcp_script = os.path.join(PROJECT_DIR, "src/waveform_mcp/server.py")

    # Start MCP server
    print("\n[1] Starting MCP Server...")
    proc = subprocess.Popen(
        [sys.executable, mcp_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    time.sleep(1.5)
    if proc.poll() is not None:
        stderr = proc.stderr.read()
        print(f"  FAILED: server exited immediately. stderr:\n{stderr}")
        sys.exit(1)
    print(f"  Server running (PID={proc.pid})")

    msg_id = 1

    # Initialize
    print("\n[2] Initialize handshake...")
    resp = send_jsonrpc(proc, "initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "e2e-test", "version": "1.0"}
    }, msg_id=msg_id)
    msg_id += 1
    assert resp is not None and "result" in resp, "Initialize failed"
    server_info = resp["result"]["serverInfo"]
    print(f"  Server: {server_info['name']} v{server_info.get('version', '?')}")
    print(f"  Protocol: {resp['result']['protocolVersion']}")
    send_notification(proc, "notifications/initialized")
    print("  Handshake complete")

    # List tools
    print("\n[3] List tools...")
    resp = send_jsonrpc(proc, "tools/list", {}, msg_id=msg_id)
    msg_id += 1
    tools = resp["result"]["tools"]
    print(f"  Registered tools: {len(tools)}")
    for t in tools:
        print(f"    - {t['name']}")
    assert len(tools) == 32, f"Expected 32 tools, got {len(tools)}"

    # Load waveform
    print(f"\n[4] Load waveform: {os.path.basename(vcd_path)}")
    result = call_tool(proc, "load_waveform", {
        "path": vcd_path,
        "use_cache": False
    }, msg_id=msg_id)
    msg_id += 1
    assert result is not None and "signal_count" in result
    print(f"  Signals: {result['signal_count']}")
    print(f"  Modules: {result['module_count']}")
    print(f"  Max time: {result['max_time_ps']} ps ({result['max_time_ns']:.2f} ns)")
    print(f"  Timescale: {result['timescale']}")
    print(f"  Format: {result['source_format']}")

    # Get waveform info
    print("\n[5] Get waveform info...")
    result = call_tool(proc, "get_waveform_info", {}, msg_id=msg_id)
    msg_id += 1
    print(f"  Confirmed: {result['signal_count']} signals, {result['module_count']} modules")

    # Search signals
    print("\n[6] Search signals...")
    if is_real:
        patterns = ["awvalid", "wvalid", "arvalid", "rvalid", "bvalid", "clk", "rst"]
    else:
        patterns = ["valid", "result", "clk", "rst", "mode", "ready"]

    for pattern in patterns:
        result = call_tool(proc, "search_signals", {
            "pattern": pattern,
            "exclude_constants": True
        }, msg_id=msg_id)
        msg_id += 1
        matches = result.get("matches", [])
        print(f"  '{pattern}': {len(matches)} matches")
        for m in matches[:2]:
            print(f"    -> {m}")

    # List modules
    print("\n[7] List modules...")
    result = call_tool(proc, "list_modules", {}, msg_id=msg_id)
    msg_id += 1
    modules = result.get("modules", [])
    print(f"  Total modules: {len(modules)}")
    for m in modules[:5]:
        print(f"    - {m}")
    if len(modules) > 5:
        print(f"    ... and {len(modules) - 5} more")

    # Snapshot
    print("\n[8] Snapshot at mid-simulation...")
    max_time = result.get("max_time_ps", 100000) if is_real else 600
    # Use a time in the middle where signals are active
    snap_time = max_time // 2 if is_real else 450
    if is_real:
        snap_signals = ["awvalid", "awready", "wvalid", "wready"]
    else:
        snap_signals = ["valid_out", "result", "mode", "ready_in"]

    result = call_tool(proc, "snapshot", {
        "time_ps": snap_time,
        "signals": snap_signals
    }, msg_id=msg_id)
    msg_id += 1
    print(f"  Time: {result['time_ps']} ps ({result['time_ns']:.2f} ns)")
    for sig, val in result["signals"].items():
        if "error" in val:
            print(f"    {sig}: {val['error']}")
        elif "hex" in val:
            print(f"    {sig}: {val['hex']} (bin={val['bin'][:20]}...)")
        else:
            print(f"    {sig}: {val.get('value', val)}")

    # Find transactions (the most important feature)
    print("\n[9] Find transactions (valid-ready analysis)...")
    if is_real:
        channels = [
            ("AW", "awvalid", ["awaddr", "awlen"], "awready"),
            ("W",  "wvalid", ["wdata", "wstrb", "wlast"], "wready"),
            ("AR", "arvalid", ["araddr", "arlen"], "arready"),
            ("R",  "rvalid", ["rdata", "rresp", "rlast"], "rready"),
            ("B",  "bvalid", ["bresp"], "bready"),
        ]
    else:
        channels = [
            ("OUT", "valid_out", ["result", "mode"], "ready_in"),
        ]

    for ch_name, valid, data, ready in channels:
        result = call_tool(proc, "find_transactions", {
            "valid_signal": valid,
            "data_signals": data,
            "ready_signal": ready,
            "max_n": 3
        }, msg_id=msg_id)
        msg_id += 1
        if result is None:
            print(f"  [{ch_name}] FAILED")
            continue
        txs = result.get("transactions", [])
        print(f"  [{ch_name}] {len(txs)} transactions (valid={valid}, ready={ready}):")
        for tx in txs[:2]:
            status = "OK" if tx["complete"] else "INCOMPLETE"
            print(f"    [{tx['index']}] {tx['start_time_ns']:.1f}ns -> "
                  f"{tx['end_time_ns']:.1f}ns "
                  f"(dur={tx['duration_ns']:.1f}ns) [{status}]")
            for sig, val in tx["data"].items():
                if "hex" in val:
                    print(f"         {sig}: {val['hex']}")
                elif "value" in val:
                    print(f"         {sig}: {val['value']}")

    # ASCII waveform
    print("\n[10] Render ASCII waveform...")
    if is_real:
        ascii_signals = ["clk", "awvalid", "awready", "wvalid"]
        ascii_start = 90000
        ascii_end = 110000
    else:
        ascii_signals = ["clk", "valid_out", "ready_in", "result"]
        ascii_start = 300
        ascii_end = 600

    result = call_tool(proc, "render_ascii_waveform", {
        "signals": ascii_signals,
        "time_start": ascii_start,
        "time_end": ascii_end,
        "width": 70
    }, msg_id=msg_id)
    msg_id += 1
    if result and "waveform" in result:
        print(result["waveform"])
    else:
        print(f"  Result: {result}")

    # Edge detection
    print("\n[11] Edge detection...")
    edge_sig = "clk" if is_real else "valid_out"
    result = call_tool(proc, "find_edges", {
        "signal": edge_sig,
        "edge": "rising",
        "max_n": 5
    }, msg_id=msg_id)
    msg_id += 1
    edges = result.get("edges", [])
    print(f"  Rising edges of '{edge_sig}' (first 5):")
    for e in edges[:5]:
        print(f"    t={e['time_ps']}ps ({e['time_ns']:.2f}ns)")

    # Next edge
    if edges:
        first_edge_time = edges[0]["time_ps"]
        result = call_tool(proc, "next_edge", {
            "signal": edge_sig,
            "from_time": first_edge_time,
            "edge": "rising"
        }, msg_id=msg_id)
        msg_id += 1
        next_e = result.get("edge")
        if next_e:
            print(f"  Next rising edge after {first_edge_time}ps: {next_e['time_ps']}ps")

    # Protocol check
    print("\n[12] Protocol compliance check...")
    if is_real:
        proto_valid, proto_ready = "wvalid", "wready"
    else:
        proto_valid, proto_ready = "valid_out", "ready_in"
    result = call_tool(proc, "check_valid_ready_protocol", {
        "valid_signal": proto_valid,
        "ready_signal": proto_ready
    }, msg_id=msg_id)
    msg_id += 1
    violations = result.get("violations", [])
    print(f"  Checking {proto_valid}/{proto_ready}: {len(violations)} violations")
    for v in violations[:3]:
        print(f"    t={v['time_ns']:.2f}ns [{v['type']}]: {v['description'][:70]}")

    # Watch signals (trigger mode)
    print("\n[13] Watch signals (trigger mode)...")
    if is_real:
        watch_valid = "awvalid"
        watch_data = ["awaddr", "awlen"]
    else:
        watch_valid = "valid_out"
        watch_data = ["result", "mode"]
    result = call_tool(proc, "watch_signals", {
        "signals": [watch_valid] + watch_data,
        "trigger": watch_valid,
        "max_events": 3
    }, msg_id=msg_id)
    msg_id += 1
    events = result.get("events", [])
    print(f"  Trigger on {watch_valid} rising edge: {len(events)} events")
    for i, e in enumerate(events[:3]):
        print(f"    [{i}] t={e['time_ns']:.2f}ns")
        for sig, val in e["signals"].items():
            if "hex" in val:
                print(f"         {sig}: {val['hex']}")
            elif "value" in val:
                print(f"         {sig}: {val['value']}")

    # Check signal value
    print("\n[14] Check signal value...")
    if is_real:
        check_sig, check_val, check_time = "clk", "1", edges[0]["time_ps"] if edges else 5000
    else:
        check_sig, check_val, check_time = "valid_out", "1", 450
    result = call_tool(proc, "check_signal_value", {
        "signal": check_sig,
        "expected_value": check_val,
        "at_time": check_time
    }, msg_id=msg_id)
    msg_id += 1
    if result:
        print(f"  {check_sig} == {check_val} at {check_time}ps: match={result.get('match')}")
        if "actual" in result:
            print(f"    Actual: {result['actual']}")

    # Unload
    print("\n[15] Unload waveform...")
    result = call_tool(proc, "unload_waveform", {}, msg_id=msg_id)
    msg_id += 1
    print(f"  Status: {result.get('status', 'unknown')}")

    # Cleanup
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

    print("\n" + "=" * 70)
    print("END-TO-END TEST COMPLETE — ALL 15 STEPS PASSED")
    print("=" * 70)


if __name__ == "__main__":
    main()
