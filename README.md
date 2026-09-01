# Waveform MCP — AI-Friendly VCD/FSDB Waveform Debugger

A Model Context Protocol (MCP) server that gives AI agents the ability to read, analyze, and debug VCD/FSDB waveform files from digital circuit simulations.

Parse a waveform once, then query signals, find AXI transactions, render ASCII waveforms, and validate protocol compliance — all through structured JSON-RPC tools.

## Features

- **Stateful session**: Parse once, query many times. Large files cached in memory.
- **VCD + FSDB support**: Native VCD parsing; FSDB via Verdi's `fsdb2vcd` auto-conversion.
- **17 structured tools**: Signal search, snapshot, edge detection, transaction analysis, ASCII rendering, protocol checking, and more.
- **Smart signal search**: Ranked relevance matching (exact > base name > suffix > component > substring), with support for bit-select suffixes like `wdata[31:0]`.
- **AXI transaction analysis**: Automatically extract valid-ready transactions from all 5 AXI channels (AW/W/B/AR/R) with captured data values.
- **ASCII waveform rendering**: View timing diagrams directly in the conversation without a waveform viewer.
- **Protocol compliance checking**: Detect valid-ready handshake violations.
- **Pickle cache**: Large files reload in seconds instead of minutes.
- **CLI fallback**: Human-friendly command-line interface for manual debugging.

## Architecture

```
waveform_core.py (core library, no MCP dependency)
    ├── waveform_mcp.py   (MCP Server — 17 tools over stdio JSON-RPC)
    └── debug_waveform.py (CLI — backward-compatible, human-friendly)
```

The core library (`waveform_core.py`) contains all parsing and analysis logic. It can be used standalone in Python scripts, or exposed via MCP or CLI.

## Installation

### Requirements

- Python >= 3.10
- `mcp >= 2.0` (for MCP Server; CLI and core library don't need it)
- Verdi with `fsdb2vcd` in PATH (only for FSDB files; VCD files don't need it)

### Install MCP dependency

```bash
pip install "mcp[cli]"
```

### Clone / copy the project

```bash
# All files are self-contained in this directory
cd D:\workspace\waveform_mcp
```

No build step required. The project is pure Python.

## MCP Server Deployment

### Claude Desktop

Edit `claude_desktop_config.json` (location varies by OS):

**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
**Linux:** `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "waveform-debugger": {
      "command": "python",
      "args": ["D:\\workspace\\waveform_mcp\\waveform_mcp.py"]
    }
  }
}
```

Restart Claude Desktop. The server will appear in the MCP status indicator with 17 tools.

### Cursor

Create or edit `.cursor/mcp.json` in your project root:

```json
{
  "mcpServers": {
    "waveform-debugger": {
      "command": "python",
      "args": ["D:\\workspace\\waveform_mcp\\waveform_mcp.py"]
    }
  }
}
```

Restart Cursor. Enable the server in Settings > MCP.

### Other MCP-compatible clients

Any MCP 2.x-compatible client (Cline, Continue, custom agents) can connect via stdio:

```json
{
  "command": "python",
  "args": ["D:\\workspace\\waveform_mcp\\waveform_mcp.py"]
}
```

### Verify the server is working

```bash
# List registered tools (should show 17)
python -c "import asyncio, sys; sys.path.insert(0,'.'); from waveform_mcp import server; print(asyncio.run(server.list_tools()).__len__())"

# Run full MCP communication test
python test_mcp_server.py
```

## Tool Reference

### Session Management

| Tool | Description |
|---|---|
| `load_waveform(path, use_cache=true)` | Load a VCD/FSDB file and parse into memory. Must be called first. |
| `get_waveform_info()` | Get signal count, module count, max time, timescale, module list. |
| `unload_waveform()` | Unload waveform and free memory. |

### Signal Browsing & Search

| Tool | Description |
|---|---|
| `list_modules()` | List all module hierarchy paths. |
| `list_signals(module?, pattern?)` | List signals, optionally filtered by module or name pattern. |
| `search_signals(pattern, match_mode="auto", exclude_constants=false)` | Search signals by name. `auto` mode ranks by relevance. Supports `[31:0]` suffixes. |

**Match modes:**
- `auto` — ranked relevance (recommended)
- `exact` — exact full path match
- `suffix` — base name ends with pattern (supports bit-select suffixes)
- `contains` — case-insensitive substring
- `regex` — regular expression

### Time Queries

| Tool | Description |
|---|---|
| `snapshot(time_ps, signals)` | Get signal values at a specific time (bin/hex/dec). |
| `watch_signals(signals, trigger?, time_window?, max_events=10)` | Track values over time. Trigger on rising edge, or filter by time window. |
| `next_edge(signal, from_time, edge="rising")` | Find next rising/falling edge after a time. |
| `prev_edge(signal, from_time, edge="rising")` | Find previous rising/falling edge before a time. |
| `find_edges(signal, edge="both", max_n=100)` | Find all edges of a signal. |

### Transaction Analysis

| Tool | Description |
|---|---|
| `find_transactions(valid_signal, data_signals, ready_signal?, max_n=10)` | Find valid-ready transactions and capture data values at each start. |
| `compare_transaction_fields(transactions, expected_field, actual_field)` | Compare two fields across all transactions, find mismatches. |

### Visualization

| Tool | Description |
|---|---|
| `render_ascii_waveform(signals, time_start, time_end, width=80)` | Render ASCII timing diagram with time scale. |

### Validation & Checking

| Tool | Description |
|---|---|
| `check_signal_value(signal, expected_value, at_time)` | Check if signal equals expected value (bin/hex/dec). |
| `find_signal_mismatch(signal_a, signal_b, time_window?)` | Find times when two signals differ. |
| `check_valid_ready_protocol(valid_signal, ready_signal)` | Detect valid-ready handshake violations. |

## Example Workflow (Agent Debugging AXI2MEM)

Here's how an agent would use the tools to debug a waveform:

```
1. load_waveform(path="/path/to/axi2mem_tb.vcd")
   → 671 signals, 66 modules, 475us max time

2. search_signals(pattern="awvalid", exclude_constants=true)
   → ["axi2mem_tb.awvalid", ...]

3. find_transactions(
     valid_signal="awvalid",
     data_signals=["awaddr", "awlen", "awsize", "awburst"],
     ready_signal="awready",
     max_n=5
   )
   → 5 write address transactions with addresses and lengths

4. find_transactions(
     valid_signal="wvalid",
     data_signals=["wdata", "wstrb", "wlast"],
     ready_signal="wready",
     max_n=5
   )
   → 5 write data transactions:
     [0] 115ns wdata=0xDEADBEEF wstrb=0xF wlast=1
     [1] 385ns wdata=0xA0000000 wstrb=0xF wlast=0
     ...

5. render_ascii_waveform(
     signals=["clk", "awvalid", "awready", "wvalid", "wready"],
     time_start=90000, time_end=110000, width=80
   )
   → ASCII timing diagram showing handshake timing

6. check_valid_ready_protocol(valid_signal="wvalid", ready_signal="wready")
   → 0 violations (clean protocol)
```

## CLI Usage

The CLI (`debug_waveform.py`) provides a human-friendly interface for manual debugging. It is backward-compatible with the original script.

### List signals

```bash
python debug_waveform.py --vcd waveform.vcd --list-signals
python debug_waveform.py --vcd waveform.vcd --list-signals --pattern valid
```

### Snapshot at a time

```bash
python debug_waveform.py --vcd waveform.vcd --watch result mode --time 95000
python debug_waveform.py --vcd waveform.vcd --watch result mode --time 95000 --json
```

### Time-series with trigger

```bash
python debug_waveform.py --vcd waveform.vcd --watch result mode --trigger valid -n 20
```

### Time window trace

```bash
python debug_waveform.py --vcd waveform.vcd --watch valid result --time 95000-97500
```

### Transaction analysis (new)

```bash
python debug_waveform.py --vcd waveform.vcd \
  --transactions valid_out \
  --data result mode overflow \
  --ready ready_in \
  -n 5
```

### ASCII waveform (new)

```bash
python debug_waveform.py --vcd waveform.vcd \
  --ascii clk valid_out ready_in result \
  --time 90000-110000 \
  --width 100
```

### FSDB support

```bash
python debug_waveform.py --vcd waveform.fsdb --watch result --time 95000
```

Requires `fsdb2vcd` from Verdi in PATH.

### Cache (new)

```bash
python debug_waveform.py --vcd huge.vcd --cache --watch result --time 95000
```

First load parses and saves cache; subsequent loads are ~5x faster.

## Python API Usage

Use the core library directly in scripts:

```python
from waveform_core import WaveformSession

# Load waveform
session = WaveformSession("/path/to/waveform.vcd", use_cache=True)

# Search signals
valid_signals = session.search_signals("valid", exclude_constants=True)

# Snapshot
snap = session.snapshot(95000, ["result", "mode"])
print(snap["signals"]["result"]["hex"])

# Find AXI transactions
txs = session.find_transactions(
    "awvalid", ["awaddr", "awlen"],
    ready_signal="awready", max_n=10
)
for tx in txs:
    print(f"  addr={tx['data']['awaddr']['hex']} len={tx['data']['awlen']['hex']}")

# ASCII waveform
wave = session.render_ascii(["clk", "valid", "ready"], 90000, 110000, width=80)
print(wave)

# Protocol check
violations = session.check_valid_ready_protocol("valid", "ready")

session.unload()
```

## FSDB Support

FSDB (Fast Signal Database) is Synopsys Verdi's proprietary format. Since it's not open, this project uses Verdi's `fsdb2vcd` command-line tool for conversion:

1. When you load a `.fsdb` file, the server automatically calls `fsdb2vcd` to convert it to a temporary VCD.
2. The converted VCD is then parsed normally.
3. The temporary file is cleaned up on unload.

**Requirements:**
- Verdi installed with `fsdb2vcd` in PATH, or
- Set `VERDI_HOME` environment variable, or
- Pass `fsdb2vcd_path` explicitly in Python API

**Limitations:**
- Conversion adds overhead (proportional to file size).
- FSDB-specific features (like signal hierarchy browsing in Verdi) are not available.
- For very large FSDB files, consider converting to VCD manually first.

## Testing

### Core library tests (synthetic VCD)

```bash
python test_waveform_core.py
```

12 tests covering: load/parse, search, snapshot, transactions, edges, ASCII rendering, protocol check, cache, watch signals, mismatch detection, module listing.

### MCP communication tests

```bash
python test_mcp_server.py
```

8 tests covering the full stdio JSON-RPC lifecycle: initialize, tools/list, load_waveform, search, snapshot, transactions, ASCII rendering, unload.

### End-to-end agent workflow test

```bash
python test_e2e_mcp.py                          # auto-detects real VCD, falls back to synthetic
python test_e2e_mcp.py /path/to/your/waveform.vcd
```

15-step simulation of a full agent debugging session over real stdio JSON-RPC: initialize → tools/list → load → search (7 patterns) → list_modules → snapshot → find_transactions (all AXI channels) → render_ascii → find_edges/next_edge → protocol_check → watch_signals (trigger) → check_signal_value → unload. Uses real AXI2MEM VCD when available.

### Real VCD tests

```bash
python test_real_vcd.py /path/to/your/waveform.vcd
```

10 tests against a real waveform: load performance, module/signal inventory, search patterns, snapshot at multiple times, edge detection, watch with trigger, AXI transaction analysis (5 channels), ASCII rendering, protocol check, cache performance.

### Generate a test VCD

```bash
python generate_test_vcd.py
```

Creates `test_waveform.vcd` with a simple valid-ready pipeline for quick testing.

## File Structure

```
waveform_mcp/
├── AGENTS.md                    # Agent rules file (project context, run commands, conventions)
├── README.md                    # This file
├── WAVEFORM_MCP_DESIGN.md      # Detailed design document (architecture, API, roadmap)
├── waveform_core.py             # Core library: parsing, querying, analysis (no MCP dep)
├── waveform_mcp.py              # MCP Server: 17 tools over stdio JSON-RPC
├── debug_waveform.py            # CLI: human-friendly command-line interface
├── generate_test_vcd.py         # Test VCD generator
├── test_waveform_core.py        # Core library test suite (12 tests)
├── test_mcp_server.py           # MCP communication test suite (8 tests)
├── test_e2e_mcp.py              # End-to-end agent workflow test (15 steps, real VCD support)
├── test_real_vcd.py             # Real VCD test suite (10 tests)
└── test_waveform.vcd            # Generated test VCD (small, synthetic)
```

## Performance

Measured on a 22MB VCD (671 signals, 475us simulation):

| Operation | Time |
|---|---|
| Initial parse | 2.0s |
| Cache load (2nd time) | 0.75s |
| Snapshot query | 0.1-0.6ms |
| Transaction analysis (5 tx) | 0.2ms |
| ASCII render (80 chars) | 0.3ms |
| Protocol check | 0.3ms |

For files >100MB, use `--cache` or `use_cache=True` to avoid re-parsing.

## Troubleshooting

### "No module named 'mcp'"

Install the MCP SDK:
```bash
pip install "mcp[cli]"
```

### "fsdb2vcd not found"

- Ensure Verdi is installed and `fsdb2vcd` is in PATH.
- Or set the `VERDI_HOME` environment variable.
- Or convert FSDB to VCD manually: `fsdb2vcd -i input.fsdb -o output.vcd`

### MCP server not showing up in client

- Check the path in the config is correct (use absolute paths).
- Check Python is in PATH (use full path to python.exe if needed).
- Run `python waveform_mcp.py` directly — it should start and wait for input (no errors).
- Check client logs for connection errors.

### Signal search returns too many results

- Use `exclude_constants=true` to filter out parameters and constants.
- Use more specific patterns (e.g., `awvalid` instead of `valid`).
- Use `match_mode="suffix"` for exact base-name suffix matching.

### ASCII waveform looks wrong

- Ensure the time window is correct (in picoseconds).
- For multi-bit signals, values are shown as hex labels at change points.
- Increase `width` for more detail.

## Design Document

See [WAVEFORM_MCP_DESIGN.md](WAVEFORM_MCP_DESIGN.md) for the full design document, including:
- Detailed architecture and design principles
- Complete API specification
- Tool-by-tool parameter reference
- FSDB support design (two approaches)
- Deployment configuration for all clients
- Extension roadmap (v1.1, v1.2, v2.0)
- Verification checklist

## License

Internal use.
