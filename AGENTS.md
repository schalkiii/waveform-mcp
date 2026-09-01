# waveform_mcp

MCP Server that lets AI agents read, analyze, and debug VCD/FSDB waveform files from digital circuit simulations. 17 tools over stdio JSON-RPC: signal search, snapshot, edge detection, AXI valid-ready transaction analysis, ASCII waveform rendering, protocol compliance checking.

Repository: https://github.com/schalkiii/waveform-mcp

## Run

```bash
# MCP Server (stdio, for MCP clients)
python waveform_mcp.py

# CLI (manual debugging)
python debug_waveform.py --vcd waveform.vcd --list-signals
python debug_waveform.py --vcd waveform.vcd --watch result --time 95000
python debug_waveform.py --vcd waveform.vcd --transactions valid_out --data result --ready ready_in

# MCP Inspector (web UI)
mcp dev waveform_mcp.py

# Tests
python test_waveform_core.py    # 12 core library tests
python test_mcp_server.py       # 8 MCP stdio communication tests
python test_e2e_mcp.py          # 15-step end-to-end agent workflow test
python test_real_vcd.py [vcd]   # 10 tests against a real waveform
```

## Stack

- Python >= 3.10, pure stdlib for core (`waveform_core.py`)
- MCP SDK 2.x (`mcp[cli]`) for server only — core has zero MCP dependency
- VCD native streaming parser; FSDB via Verdi `fsdb2vcd` auto-conversion
- Pickle cache for large file reloads

## Layout & Conventions

```
waveform_core.py    Core library: WaveformSession class, all parsing/analysis
waveform_mcp.py     MCP Server: 17 @server.tool wrappers, thin layer over core
debug_waveform.py   CLI: backward-compatible, adds --transactions/--ascii/--cache
test_*.py           Test suites (synthetic + real VCD + e2e)
generate_test_vcd.py  Small valid-ready pipeline VCD generator
WAVEFORM_MCP_DESIGN.md  Full design doc (architecture, API, roadmap)
```

- Code comments in English; user-facing docs in Chinese/English as needed.
- Time is always in **picoseconds** internally; APIs accept ps and return ns for display.
- Signal names support bit-select suffixes (`wdata[31:0]`) in search and resolve.
- `search_signals` uses 5-level ranked matching: exact > base name > suffix > path component > substring.
- MCP 2.x stdio uses **newline-delimited JSON**, not Content-Length framing.

## Current State

- v1.0 complete: 17 tools, VCD + FSDB, AXI transaction analysis, ASCII render, protocol check, cache.
- Verified on synthetic VCD (8 signals) and real AXI2MEM VCD (22MB, 671 signals, 475us) — all test suites pass.
- MCP Inspector verified: `mcp dev` starts successfully on http://127.0.0.1:6274.
- Not yet deployed to any MCP client (Claude Desktop / Cursor) — config not written.

## Next Steps

- Deploy to Cursor or Claude Desktop and verify agent actually calls tools in conversation.
- v1.1: group/transaction correlation (link AW+W+B, AR+R), bus-level protocol checks.
- v1.2: SHM/FSDB native reader (avoid fsdb2vcd), signal value change diff, time-mark bookmarks.
