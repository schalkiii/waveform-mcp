"""waveform_mcp - MCP Server for VCD/FSDB waveform analysis.

Let AI agents read, analyze, and debug digital circuit simulation waveforms.
32 tools over stdio JSON-RPC: signal search, snapshot, edge detection,
AXI valid-ready transaction analysis, burst aggregation, AXI write/read
correlation, protocol compliance checking, clock analysis, signal activity,
multi-session comparison, signal aliases, ASCII waveform rendering.
"""

__version__ = "1.2.0"
__all__ = ["WaveformSession", "coerce_time_to_ps", "classify_edge"]

from .core import WaveformSession, coerce_time_to_ps, classify_edge
