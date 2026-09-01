#!/usr/bin/env python3
"""Test MCP Server stdio communication by sending JSON-RPC messages."""
import sys
import os
import json
import subprocess
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def send_jsonrpc(proc, method, params=None, msg_id=1):
    """Send a JSON-RPC request and return the response.

    MCP 2.x stdio uses newline-delimited JSON (one JSON object per line).
    """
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
        # Check if process died
        if proc.poll() is not None:
            stderr = proc.stderr.read()
            print(f"  [DEBUG] Process exited with code {proc.returncode}")
            print(f"  [DEBUG] stderr: {stderr}")
        return None
    return json.loads(response_line)


def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(script_dir)
    mcp_script = os.path.join(project_root, "src", "waveform_mcp", "server.py")
    test_vcd = os.path.join(script_dir, "test_waveform.vcd")

    print("Starting MCP Server...")
    proc = subprocess.Popen(
        [sys.executable, mcp_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    try:
        # Give server time to start
        time.sleep(3)

        # Check if server is still running
        if proc.poll() is not None:
            stderr = proc.stderr.read()
            print(f"Server exited immediately with code {proc.returncode}")
            print(f"stderr: {stderr}")
            return

        # 1. Initialize
        print("\n=== Test 1: Initialize ===")
        resp = send_jsonrpc(proc, "initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"}
        }, msg_id=1)
        print(f"  Response: {json.dumps(resp, indent=2)[:500]}")
        assert resp is not None
        assert "result" in resp
        print("  PASS")

        # Send initialized notification (newline-delimited JSON)
        notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        proc.stdin.write(notif)
        proc.stdin.flush()

        # 2. List tools
        print("\n=== Test 2: List Tools ===")
        resp = send_jsonrpc(proc, "tools/list", {}, msg_id=2)
        tools = resp["result"]["tools"]
        print(f"  Total tools: {len(tools)}")
        for t in tools:
            print(f"    - {t['name']}")
        assert len(tools) == 32
        print("  PASS")

        # 3. Load waveform
        print("\n=== Test 3: Load Waveform ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "load_waveform",
            "arguments": {"path": test_vcd, "use_cache": False}
        }, msg_id=3)
        print(f"  Response: {json.dumps(resp, indent=2)[:500]}")
        assert "result" in resp
        content = resp["result"]["content"]
        assert len(content) > 0
        text_content = content[0]["text"]
        data = json.loads(text_content)
        assert data["signal_count"] == 8
        print(f"  Loaded {data['signal_count']} signals, max_time={data['max_time_ps']}ps")
        print("  PASS")

        # 4. Search signals
        print("\n=== Test 4: Search Signals ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "search_signals",
            "arguments": {"pattern": "valid"}
        }, msg_id=4)
        content = resp["result"]["content"]
        data = json.loads(content[0]["text"])
        print(f"  Matches for 'valid': {data['matches']}")
        assert len(data["matches"]) >= 2
        print("  PASS")

        # 5. Snapshot
        print("\n=== Test 5: Snapshot ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "snapshot",
            "arguments": {"time_ps": 450, "signals": ["valid_out", "result"]}
        }, msg_id=5)
        content = resp["result"]["content"]
        data = json.loads(content[0]["text"])
        print(f"  Time: {data['time_ps']}ps")
        print(f"  valid_out: {data['signals']['valid_out']}")
        print(f"  result: {data['signals']['result']}")
        assert data["signals"]["valid_out"]["value"] == "1"
        assert data["signals"]["result"]["hex"] == "0x0000000FA"
        print("  PASS")

        # 6. Find transactions
        print("\n=== Test 6: Find Transactions ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "find_transactions",
            "arguments": {
                "valid_signal": "valid_out",
                "data_signals": ["result", "mode"],
                "ready_signal": "ready_in",
                "max_n": 5
            }
        }, msg_id=6)
        content = resp["result"]["content"]
        data = json.loads(content[0]["text"])
        txs = data["transactions"]
        print(f"  Found {len(txs)} transactions")
        for tx in txs:
            print(f"    [{tx['index']}] {tx['start_time_ns']:.1f}ns "
                  f"complete={tx['complete']} result={tx['data']['result'].get('hex', '?')}")
        assert len(txs) == 2
        print("  PASS")

        # 7. ASCII waveform
        print("\n=== Test 7: ASCII Waveform ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "render_ascii_waveform",
            "arguments": {
                "signals": ["clk", "valid_out"],
                "time_start": 300,
                "time_end": 600,
                "width": 50
            }
        }, msg_id=7)
        content = resp["result"]["content"]
        data = json.loads(content[0]["text"])
        print(data["waveform"])
        assert "waveform" in data
        print("  PASS")

        # 8. Unload
        print("\n=== Test 8: Unload Waveform ===")
        resp = send_jsonrpc(proc, "tools/call", {
            "name": "unload_waveform",
            "arguments": {}
        }, msg_id=8)
        content = resp["result"]["content"]
        data = json.loads(content[0]["text"])
        print(f"  Status: {data['status']}")
        assert data["status"] == "unloaded"
        print("  PASS")

        print("\n" + "=" * 60)
        print("ALL MCP COMMUNICATION TESTS PASSED")
        print("=" * 60)

    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
