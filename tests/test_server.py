#!/usr/bin/env python3
"""Test the optional MCP front end over stdio JSON-RPC.

The CLI in wf.py is the primary interface; this test only proves the MCP
wrapper keeps working and exposes every query the CLI has.
"""
import json
import os
import subprocess
import sys
import time

EXPECTED_TOOLS = {
    "load_waveform", "close_session", "check_environment", "waveform_info",
    "list_signals", "read_values", "watch_signals", "find_edges",
    "find_transactions", "analyze_axi", "check_protocol", "analyze_clock",
    "signal_activity", "render_ascii_wave", "diff_waveforms",
}


def send_jsonrpc(proc, method, params=None, msg_id=1):
    """Send a JSON-RPC request and return the response (newline-delimited)."""
    request = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        request["params"] = params

    proc.stdin.write(json.dumps(request) + "\n")
    proc.stdin.flush()

    line = proc.stdout.readline()
    if not line:
        if proc.poll() is not None:
            print(f"  [DEBUG] process exited with {proc.returncode}")
            print(f"  [DEBUG] stderr: {proc.stderr.read()}")
        return None
    return json.loads(line)


def call(proc, name, arguments, msg_id):
    """Call one tool and return the decoded payload."""
    resp = send_jsonrpc(proc, "tools/call",
                        {"name": name, "arguments": arguments}, msg_id=msg_id)
    assert resp is not None, f"{name}: no response"
    assert "result" in resp, f"{name}: {resp}"
    payload = json.loads(resp["result"]["content"][0]["text"])
    return payload


def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(script_dir)
    mcp_script = os.path.join(project_root, "src", "waveform_mcp", "server.py")
    test_vcd = os.path.join(script_dir, "test_waveform.vcd")

    print("Starting MCP server...")
    proc = subprocess.Popen(
        [sys.executable, mcp_script],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1,
    )

    try:
        time.sleep(2)
        if proc.poll() is not None:
            print(f"Server exited immediately: {proc.returncode}")
            print(proc.stderr.read())
            return 1

        print("\n=== Test 1: initialize")
        resp = send_jsonrpc(proc, "initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        }, msg_id=1)
        assert resp and "result" in resp
        proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        print("  PASS")

        print("\n=== Test 2: tools/list")
        resp = send_jsonrpc(proc, "tools/list", {}, msg_id=2)
        tools = resp["result"]["tools"]
        names = {t["name"] for t in tools}
        print(f"  {len(tools)} tools: {sorted(names)}")
        assert len(tools) == 15, f"expected 15 tools, got {len(tools)}"
        assert names == EXPECTED_TOOLS, names ^ EXPECTED_TOOLS
        for t in tools:
            assert t["inputSchema"]["type"] == "object", t["name"]
        print("  PASS")

        print("\n=== Test 3: load_waveform")
        data = call(proc, "load_waveform",
                    {"path": test_vcd, "use_cache": False}, 3)
        print(f"  {data['signal_count']} signals, backend={data['backend']}, "
              f"max={data['max_time_ps']}ps")
        assert data["signal_count"] == 8
        assert data["backend"] == "vcd"
        assert data["max_time_ps"] == 1150
        print("  PASS")

        print("\n=== Test 4: list_signals (search mode)")
        data = call(proc, "list_signals", {"match": "valid"}, 4)
        names = [row["name"] for row in data["signals"]]
        print(f"  matches: {names}")
        assert "tb.dut.valid_out" in names and len(names) >= 2
        print("  PASS")

        print("\n=== Test 5: read_values (snapshot)")
        data = call(proc, "read_values",
                    {"signals": ["valid_out", "result"], "at": ["450ps"]}, 5)
        snap = data["snapshots"][0]
        print(f"  {snap['time_ps']}ps valid_out={snap['signals']['tb.dut.valid_out']['dec']} "
              f"result={snap['signals']['tb.dut.result']['hex']}")
        assert snap["signals"]["tb.dut.valid_out"]["dec"] == 1
        assert snap["signals"]["tb.dut.result"]["hex"] == "0x0000000FA"
        print("  PASS")

        print("\n=== Test 6: find_transactions")
        data = call(proc, "find_transactions", {
            "valid": "valid_out", "data": ["result", "mode"],
            "ready": "ready_in", "max_n": 5, "burst": True,
        }, 6)
        txs = data["transactions"]
        print(f"  {len(txs)} transactions, stats={data['stats']}")
        assert len(txs) == 2
        assert data["stats"]["count"] == 2
        print("  PASS")

        print("\n=== Test 7: watch_signals (time window, any signal)")
        data = call(proc, "watch_signals", {
            "signals": ["valid_out", "result"],
            "window": ["300ps", "700ps"],
            "max_events": 10, "trigger_on": "any",
        }, 7)
        print(f"  count={data['count']} events={len(data['events'])}")
        assert data["count"] == len(data["events"]) > 0
        assert all(300 <= e["time_ps"] <= 700 for e in data["events"])
        print("  PASS")

        print("\n=== Test 8: render_ascii_wave")
        data = call(proc, "render_ascii_wave", {
            "signals": ["clk", "valid_out"],
            "from_time": "300ps", "to_time": "600ps", "width": 50,
        }, 8)
        print(data["drawing"])
        assert "clk" in data["drawing"]
        print("  PASS")

        print("\n=== Test 9: bad signal name gives a structured error")
        data = call(proc, "read_values", {"signals": ["no_such_signal"]}, 9)
        print(f"  {data}")
        entry = data["snapshots"][0]["signals"]["no_such_signal"]
        assert "error" in entry and "not found" in entry["error"]
        print("  PASS")

        print("\n=== Test 10: close_session")
        data = call(proc, "close_session", {}, 10)
        print(f"  {data}")
        assert data["closed"]
        print("  PASS")

        print("\n" + "=" * 60)
        print("ALL MCP TESTS PASSED")
        print("=" * 60)
        return 0

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
