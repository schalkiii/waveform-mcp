# waveform_mcp

MCP Server that lets AI agents read, analyze, and debug VCD/FSDB waveform files from digital circuit simulations. 32 tools over stdio JSON-RPC: signal search, snapshot, edge detection, AXI valid-ready transaction analysis, burst aggregation, AXI write/read channel correlation, protocol compliance checking, clock analysis, signal activity stats, multi-session comparison, dual-waveform diff, signal aliases, ASCII waveform rendering.

Repository: [https://github.com/schalkiii/waveform-mcp](https://github.com/schalkiii/waveform-mcp)

## Run

```
# MCP Server (stdio, for MCP clients)
python src/waveform_mcp/server.py

# CLI (manual debugging)
python src/waveform_mcp/cli.py --vcd waveform.vcd --list-signals
python src/waveform_mcp/cli.py --vcd waveform.vcd --watch result --time 95000
python src/waveform_mcp/cli.py --vcd waveform.vcd --transactions valid_out --data result --ready ready_in

# MCP Inspector (web UI)
mcp dev src/waveform_mcp/server.py

# Install as package (optional)
pip install -e .              # core only (zero dependencies)
pip install -e ".[mcp]"      # with MCP SDK

# Tests (run from project root, PYTHONPATH=src)
$env:PYTHONPATH = "src"
python tests/test_core.py       # core library tests
python tests/test_server.py     # MCP stdio communication tests (32 tools)
python tests/test_e2e.py        # 15-step end-to-end agent workflow test
python tests/test_real_vcd.py [vcd]  # tests against a real waveform
```

## Stack

* Python >= 3.10, pure stdlib for core (`src/waveform_mcp/core.py`)
* MCP SDK 2.x (`mcp[cli]`) for server only — core has zero MCP dependency
* VCD native streaming parser; FSDB via Verdi `fsdb2vcd` auto-conversion
* Pickle cache with schema versioning for large file reloads
* `pyproject.toml` for packaging (src layout, core zero deps, `mcp` optional extra)

## Layout & Conventions

```
src/waveform_mcp/
  __init__.py         Package init (version, public API exports)
  core.py             Core library: WaveformSession class, all parsing/analysis
  server.py           MCP Server: 32 @server.tool wrappers, thin layer over core
  cli.py              CLI: backward-compatible, adds --transactions/--ascii/--cache
tests/
  test_core.py        Core library tests
  test_server.py      MCP stdio communication tests (32 tools)
  test_e2e.py         15-step end-to-end agent workflow test
  test_real_vcd.py    Tests against a real waveform
  test_waveform.vcd   Synthetic test VCD (8 signals, 1150ps)
docs/
  DESIGN.md           Full design doc (architecture, API, roadmap)
examples/
  generate_test_vcd.py  Small valid-ready pipeline VCD generator
pyproject.toml        Packaging metadata (python>=3.10, src layout, core zero deps)
README.md             Project overview, installation, usage, tool reference
AGENTS.md             This file — project rules and conventions
```

* Code comments in English; user-facing docs in Chinese/English as needed.
* Time is always in **picoseconds** internally; APIs accept int (ps) or time strings ("100ns", "1.5us") and return ns for display.
* Signal names support bit-select suffixes (`wdata[31:0]`) in search and resolve.
* `search_signals` uses 5-level ranked matching: exact > base name > suffix > path component > substring.
* MCP 2.x stdio uses **newline-delimited JSON**, not Content-Length framing.
* `SignalChange` uses `__slots__` for memory efficiency (~27% lower peak memory).
* Pickle cache includes `CACHE_SCHEMA_VERSION`; mismatched caches are automatically invalidated and re-parsed.
* Edge classification is centralized in `classify_edge(prev, cur)` — rising = non-1→1 (including z/x→1), falling = 1→non-1.
* AXI write/read correlation uses time-proximity matching to handle unequal channel transaction counts.
* Protocol data-stability check only flags changes while VALID=1 and READY=0 (not during back-to-back accepted beats).

## Tool Categories (32 tools)

1. **Session management (7)**: load_waveform, get_waveform_info, unload_waveform, list_sessions, switch_session, close_session
2. **Signal browsing & aliases (6)**: set_alias, list_aliases, remove_alias, list_modules, list_signals, search_signals
3. **Time queries (6)**: snapshot, watch_signals (trigger_on: first/any), next_edge, prev_edge, find_edges
4. **Transaction analysis (7)**: find_transactions, analyze_axi_channel (burst aggregation), get_transaction_stats, compare_transaction_fields, check_protocol_compliance, analyze_axi_write (AW+W+B correlation), analyze_axi_read (AR+R correlation)
5. **Protocol & design analysis (3)**: check_axi_protocol (bus-level), analyze_clock (period/freq/duty/jitter), signal_activity_stats (dead signals, top active)
6. **Value diff (2)**: value_diff_between_times, compare_waveforms (dual-session diff)
7. **Visualization (1)**: render_ascii_waveform (linear-scan, collision-free time scale)

## Current State

* v1.2 complete: 32 tools, VCD + FSDB, multi-session, AXI burst aggregation, AXI write/read channel correlation, bus-level protocol checks, clock analysis, signal activity stats, dual-waveform diff, value diff between times, transaction statistics, signal aliases, time-string inputs, trigger_on any, memory-optimized SignalChange, schema-versioned cache, linear-scan ASCII rendering, src-layout package structure.
* Verified on synthetic VCD (8 signals) and real AXI2MEM VCD (22MB, 671 signals, 475us) — all 4 test suites pass (core, MCP 32 tools, e2e 15-step, real VCD).
* MCP Inspector verified: `mcp dev` starts successfully.
* Performance (22MB VCD, 1.67M changes): clean parse 2.04s, peak memory 173MB (was 237MB), cached resolve 0.0007ms (2160x vs uncached), snapshot(6) 0.056ms (152x).
* AXI write correlation (real VCD): 11 complete transfers, 5-beat burst correctly correlated (aw->w=20ns, wburst=1910ns, wlast->b=90ns), throughput 35.9 Mbps.
* Clock analysis (real VCD): 10ns period, 100MHz, 50% duty, 0 jitter, 0 gated periods.
* Signal activity (real VCD): 671 signals, 1.67M changes, 261 dead signals, most active = clk (200 changes/us).

## Next Steps

* Deploy to Cursor or Claude Desktop and verify agent actually calls tools in conversation.
* v1.3: SHM/FSDB native reader (avoid fsdb2vcd), time-mark bookmarks, FSM state extraction, transaction export to CSV/JSON.
* v1.4: GUI waveform viewer integration, remote waveform server mode, collaborative annotation.
