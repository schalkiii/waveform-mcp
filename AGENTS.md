# waveform_mcp

MCP Server that lets AI agents read, analyze, and debug VCD/FSDB waveform files from digital circuit simulations. 25 tools over stdio JSON-RPC: signal search, snapshot, edge detection, AXI valid-ready transaction analysis, burst aggregation, ASCII waveform rendering, protocol compliance checking, multi-session comparison, signal aliases.

Repository: [https://github.com/schalkiii/waveform-mcp](https://github.com/schalkiii/waveform-mcp)

## Run

```
# MCP Server (stdio, for MCP clients)
python waveform_mcp.py

# CLI (manual debugging)
python debug_waveform.py --vcd waveform.vcd --list-signals
python debug_waveform.py --vcd waveform.vcd --watch result --time 95000
python debug_waveform.py --vcd waveform.vcd --transactions valid_out --data result --ready ready_in

# MCP Inspector (web UI)
mcp dev waveform_mcp.py

# Install as package (optional)
pip install -e .              # core only (zero dependencies)
pip install -e ".[mcp]"      # with MCP SDK

# Tests
python test_waveform_core.py    # core library tests
python test_mcp_server.py       # MCP stdio communication tests (25 tools)
python test_e2e_mcp.py          # 15-step end-to-end agent workflow test
python test_real_vcd.py [vcd]   # tests against a real waveform
```

## Stack

* Python >= 3.10, pure stdlib for core (`waveform_core.py`)
* MCP SDK 2.x (`mcp[cli]`) for server only — core has zero MCP dependency
* VCD native streaming parser; FSDB via Verdi `fsdb2vcd` auto-conversion
* Pickle cache with schema versioning for large file reloads
* `pyproject.toml` for packaging (core zero deps, `mcp` optional extra)

## Layout & Conventions

```
waveform_core.py    Core library: WaveformSession class, all parsing/analysis
waveform_mcp.py     MCP Server: 25 @server.tool wrappers, thin layer over core
debug_waveform.py   CLI: backward-compatible, adds --transactions/--ascii/--cache
pyproject.toml      Packaging metadata (python>=3.10, core zero deps)
test_*.py           Test suites (synthetic + real VCD + e2e)
generate_test_vcd.py  Small valid-ready pipeline VCD generator
WAVEFORM_MCP_DESIGN.md  Full design doc (architecture, API, roadmap)
```

* Code comments in English; user-facing docs in Chinese/English as needed.
* Time is always in **picoseconds** internally; APIs accept int (ps) or time strings ("100ns", "1.5us") and return ns for display.
* Signal names support bit-select suffixes (`wdata[31:0]`) in search and resolve.
* `search_signals` uses 5-level ranked matching: exact > base name > suffix > path component > substring.
* MCP 2.x stdio uses **newline-delimited JSON**, not Content-Length framing.
* `SignalChange` uses `__slots__` for memory efficiency (~27% lower peak memory).
* Pickle cache includes `CACHE_SCHEMA_VERSION`; mismatched caches are automatically invalidated and re-parsed.
* Edge classification is centralized in `classify_edge(prev, cur)` — rising = non-1→1 (including z/x→1), falling = 1→non-1.

## Tool Categories (25 tools)

1. **Session management (7)**: load_waveform, get_waveform_info, unload_waveform, list_sessions, switch_session, close_session
2. **Signal browsing & aliases (6)**: set_alias, list_aliases, remove_alias, list_modules, list_signals, search_signals
3. **Time queries (6)**: snapshot, watch_signals (trigger_on: first/any), next_edge, prev_edge, find_edges
4. **Transaction analysis (5)**: find_transactions, analyze_axi_channel (burst aggregation), get_transaction_stats (throughput/gaps), compare_transaction_fields, check_protocol_compliance
5. **Visualization (1)**: render_ascii_waveform (linear-scan, collision-free time scale)
6. **Validation (2)**: check_signal_value, find_signal_mismatch

## Current State

* v1.1 complete: 25 tools, VCD + FSDB, multi-session, AXI burst aggregation, transaction statistics, signal aliases, time-string inputs, trigger_on any, memory-optimized SignalChange, schema-versioned cache, linear-scan ASCII rendering.
* Verified on synthetic VCD (8 signals) and real AXI2MEM VCD (22MB, 671 signals, 475us) — all 4 test suites pass (core, MCP, e2e 15-step, real VCD).
* MCP Inspector verified: `mcp dev` starts successfully.
* Performance (22MB VCD, 1.67M changes): clean parse 2.04s, peak memory 173MB (was 237MB), cached resolve 0.0007ms (2160x vs uncached), snapshot(6) 0.056ms (152x).

## Next Steps

* Deploy to Cursor or Claude Desktop and verify agent actually calls tools in conversation.
* v1.2: group/transaction correlation (link AW+W+B, AR+R), bus-level protocol checks.
* v1.3: SHM/FSDB native reader (avoid fsdb2vcd), signal value change diff, time-mark bookmarks.
