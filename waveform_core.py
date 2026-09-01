#!/usr/bin/env python3
"""
Core library for waveform debugging — VCD/FSDB parsing, querying,
transaction analysis, and ASCII rendering.

This module is transport-agnostic: it can be used by an MCP Server,
a CLI, or any other Python code. No MCP dependencies here.

Design principles:
  - Stateful: parse once, query many times via WaveformSession
  - All internal times are in picoseconds (ps)
  - Signal changes stored as sorted lists, queried via binary search
  - Structured outputs: dicts with bin/hex/dec for signal values
  - FSDB support via fsdb2vcd conversion (Verdi required)
  - Optional pickle cache for fast reload of large files
"""

import os
import re
import sys
import json
import pickle
import hashlib
import tempfile
import subprocess
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Optional, Tuple, Any, Iterator


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class SignalChange:
    """A single value change on a signal at a specific time."""
    time: int
    value: str


@dataclass
class Transaction:
    """A valid-ready transaction extracted from waveform."""
    index: int
    start_time: int
    end_time: int
    duration: int
    data: Dict[str, Dict[str, str]]
    complete: bool


@dataclass
class EdgeEvent:
    """A signal edge (rising or falling) event."""
    time: int
    edge: str  # "rising" | "falling"
    from_value: str
    to_value: str


@dataclass
class ParsedVCD:
    """Container for parsed VCD data."""
    signals: Dict[str, List[SignalChange]] = field(default_factory=dict)
    signal_widths: Dict[str, int] = field(default_factory=dict)
    signal_ids: Dict[str, str] = field(default_factory=dict)
    id_to_signal: Dict[str, str] = field(default_factory=dict)
    modules: Dict[str, List[str]] = field(default_factory=dict)  # module -> [signals]
    module_hierarchy: List[str] = field(default_factory=list)
    max_time: int = 0
    timescale: str = "ps"
    timescale_ps: int = 1  # multiplier to convert timescale units to ps
    date: str = ""
    version: str = ""
    source_path: str = ""


# ---------------------------------------------------------------------------
# Value conversion utilities
# ---------------------------------------------------------------------------

def value_to_hex(bin_str: str) -> Optional[str]:
    """Convert binary string to hex string. Returns None if contains x/z."""
    if not bin_str or any(c not in '01' for c in bin_str):
        return None
    val = int(bin_str, 2)
    width = (len(bin_str) + 3) // 4
    return f"0x{val:0{width}X}"


def value_to_dec(bin_str: str, width: int = 0) -> Optional[int]:
    """Convert binary string to decimal integer. Returns None if contains x/z or too wide."""
    if not bin_str or any(c not in '01' for c in bin_str):
        return None
    if width > 64 or len(bin_str) > 64:
        return None
    return int(bin_str, 2)


def format_signal_value(val: Optional[str], width: int = 0) -> Dict[str, Any]:
    """Format a signal value into structured dict with bin/hex/dec."""
    if val is None:
        return {"value": "N/A"}
    result: Dict[str, Any] = {"bin": val}
    hex_val = value_to_hex(val)
    if hex_val is not None:
        result["hex"] = hex_val
    dec_val = value_to_dec(val, width)
    if dec_val is not None:
        result["dec"] = dec_val
    if len(val) == 1 and val in ('0', '1', 'x', 'z'):
        result["value"] = val
    return result


def binary_search_value(changes: List[SignalChange], target_time: int) -> Optional[str]:
    """Find the value of a signal at target_time using binary search.
    Returns the value of the most recent change at or before target_time.
    """
    if not changes:
        return None
    lo, hi = 0, len(changes) - 1
    result = None
    while lo <= hi:
        mid = (lo + hi) // 2
        if changes[mid].time <= target_time:
            result = changes[mid].value
            lo = mid + 1
        else:
            hi = mid - 1
    return result


# ---------------------------------------------------------------------------
# Timescale parsing
# ---------------------------------------------------------------------------

_TIMESCALE_MAP = {
    "s": 10**12,
    "ms": 10**9,
    "us": 10**6,
    "ns": 10**3,
    "ps": 1,
    "fs": 0.001,
}


def parse_timescale(ts_str: str) -> Tuple[int, str]:
    """Parse VCD timescale string like '1ns' or '10ps' into (multiplier, unit).
    Returns (numeric_multiplier, normalized_unit).
    """
    m = re.match(r'(\d+)\s*([a-z]+)', ts_str.strip().lower())
    if not m:
        return 1, "ps"
    mult = int(m.group(1))
    unit = m.group(2)
    return mult, unit


def timescale_to_ps_multiplier(mult: int, unit: str) -> float:
    """Convert timescale (mult, unit) to ps multiplier."""
    unit_ps = _TIMESCALE_MAP.get(unit, 1)
    return mult * unit_ps


# ---------------------------------------------------------------------------
# VCD parser (streaming, optimized)
# ---------------------------------------------------------------------------

def parse_vcd(filepath: str) -> ParsedVCD:
    """Parse a VCD file into structured data.

    Optimizations over naive implementation:
      - Streaming line iteration (no readlines for huge files)
      - Pre-indexed signal change lists
      - Module hierarchy extraction
      - Correct multi-bit vector parsing including x/z
      - Timescale normalization to ps
    """
    vcd = ParsedVCD()
    vcd.source_path = os.path.abspath(filepath)
    current_time = 0
    stack: List[str] = []
    active_section = None  # For multi-line header sections ($date, $version, $timescale)
    section_buffer: List[str] = []

    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n').rstrip('\r')

            # --- Handle multi-line header sections ---
            if active_section is not None:
                if line.strip() == '$end':
                    content = ' '.join(section_buffer).strip()
                    if active_section == 'date':
                        vcd.date = content
                    elif active_section == 'version':
                        vcd.version = content
                    elif active_section == 'timescale':
                        vcd.timescale = content
                        mult, unit = parse_timescale(content)
                        vcd.timescale_ps = timescale_to_ps_multiplier(mult, unit)
                    active_section = None
                    section_buffer = []
                else:
                    section_buffer.append(line.strip())
                continue

            # --- Header section (single-line format) ---
            if line.startswith('$date'):
                rest = line[6:].strip()
                if '$end' in rest:
                    vcd.date = rest.replace('$end', '').strip()
                else:
                    active_section = 'date'
                    section_buffer = [rest] if rest else []
            elif line.startswith('$timescale'):
                rest = line[11:].strip()
                if '$end' in rest:
                    raw = rest.replace('$end', '').strip()
                    vcd.timescale = raw
                    mult, unit = parse_timescale(raw)
                    vcd.timescale_ps = timescale_to_ps_multiplier(mult, unit)
                else:
                    active_section = 'timescale'
                    section_buffer = [rest] if rest else []
            elif line.startswith('$version'):
                rest = line[8:].strip()
                if '$end' in rest:
                    vcd.version = rest.replace('$end', '').strip()
                else:
                    active_section = 'version'
                    section_buffer = [rest] if rest else []

            # --- Variable definitions ---
            elif line.startswith('$var'):
                parts = line.split()
                if len(parts) >= 5:
                    var_type = parts[1]
                    width = int(parts[2])
                    id_code = parts[3]
                    name = parts[4]
                    # Handle bit-select notation like "data[0]" or "data [0]"
                    if len(parts) > 5 and parts[5].startswith('['):
                        name = name + parts[5]

                    full_name = name
                    if stack:
                        full_name = '.'.join(stack + [name])

                    vcd.signal_ids[full_name] = id_code
                    # Keep first mapping for shared IDs (Icarus reuse across scopes)
                    if id_code not in vcd.id_to_signal:
                        vcd.id_to_signal[id_code] = full_name
                    vcd.signal_widths[full_name] = width
                    vcd.signals[full_name] = []

                    # Register in module hierarchy
                    mod_path = '.'.join(stack) if stack else "(top)"
                    if mod_path not in vcd.modules:
                        vcd.modules[mod_path] = []
                    vcd.modules[mod_path].append(full_name)

            # --- Scope management ---
            elif line.startswith('$scope'):
                parts = line.split()
                if len(parts) >= 3:
                    stack.append(parts[2])
                    mod_path = '.'.join(stack)
                    if mod_path not in vcd.module_hierarchy:
                        vcd.module_hierarchy.append(mod_path)
            elif line.startswith('$upscope'):
                if stack:
                    stack.pop()
            elif line.startswith('$enddefinitions'):
                pass

            # --- Time markers ---
            elif line.startswith('#'):
                try:
                    raw_time = int(line[1:])
                    current_time = int(raw_time * vcd.timescale_ps)
                    if current_time > vcd.max_time:
                        vcd.max_time = current_time
                except ValueError:
                    pass

            # --- Value changes: single bit (0/1/x/z + id) ---
            elif line and line[0] in ('0', '1', 'x', 'z', 'X', 'Z'):
                # Could be "0id" or "1 id" or multi-bit starting with 0/1
                # Check if it's a vector format: b1010 id
                if len(line) >= 2 and line[1] in ('0', '1', 'x', 'z', 'X', 'Z', ' '):
                    # Might be vector or single bit with space
                    if ' ' in line:
                        # "0 id" format
                        val = line[0]
                        id_code = line[1:].strip()
                    else:
                        # "0id" format (no space) — single bit
                        val = line[0]
                        id_code = line[1:].strip()
                else:
                    val = line[0]
                    id_code = line[1:].strip()

                if id_code and id_code in vcd.id_to_signal:
                    signal_name = vcd.id_to_signal[id_code]
                    vcd.signals[signal_name].append(SignalChange(current_time, val.lower()))

            # --- Value changes: vector (b/B prefix) ---
            if line.startswith('b') or line.startswith('B'):
                m = re.match(r'[bB]([01xXzZ]+)\s+(\S+)', line)
                if m:
                    value = m.group(1).lower()
                    id_code = m.group(2)
                    if id_code in vcd.id_to_signal:
                        signal_name = vcd.id_to_signal[id_code]
                        vcd.signals[signal_name].append(SignalChange(current_time, value))

            # --- Real value changes (r/R prefix) — rare, store as-is ---
            elif line.startswith('r') or line.startswith('R'):
                m = re.match(r'[rR]([\d.eE+-]+)\s+(\S+)', line)
                if m:
                    value = m.group(1)
                    id_code = m.group(2)
                    if id_code in vcd.id_to_signal:
                        signal_name = vcd.id_to_signal[id_code]
                        vcd.signals[signal_name].append(SignalChange(current_time, value))

    return vcd


# ---------------------------------------------------------------------------
# FSDB support via fsdb2vcd
# ---------------------------------------------------------------------------

def find_fsdb2vcd() -> Optional[str]:
    """Find fsdb2vcd executable in PATH or common Verdi install locations."""
    # Check PATH
    from shutil import which
    result = which('fsdb2vcd')
    if result:
        return result

    # Common Verdi install paths
    candidates = [
        os.environ.get('VERDI_HOME', ''),
        '/opt/synopsys/verdi',
        '/usr/local/synopsys/verdi',
        'C:/Synopsys/verdi',
        'D:/Synopsys/verdi',
    ]
    for base in candidates:
        if not base:
            continue
        for sub in ['bin', 'tools/bin']:
            candidate = os.path.join(base, sub, 'fsdb2vcd')
            if os.path.isfile(candidate) or os.path.isfile(candidate + '.exe'):
                return candidate
    return None


def fsdb_to_vcd(fsdb_path: str, output_dir: Optional[str] = None,
                fsdb2vcd_path: Optional[str] = None) -> str:
    """Convert FSDB file to VCD using fsdb2vcd. Returns path to generated VCD."""
    if fsdb2vcd_path is None:
        fsdb2vcd_path = find_fsdb2vcd()
    if fsdb2vcd_path is None:
        raise RuntimeError(
            "fsdb2vcd not found. Please install Verdi or add fsdb2vcd to PATH. "
            "Alternatively, convert FSDB to VCD manually and pass the .vcd file."
        )

    if output_dir is None:
        output_dir = tempfile.gettempdir()

    base_name = Path(fsdb_path).stem
    vcd_path = os.path.join(output_dir, f"{base_name}_converted.vcd")

    cmd = [fsdb2vcd, '-i', fsdb_path, '-o', vcd_path, '-nocopyright']
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(f"fsdb2vcd failed: {result.stderr}")
    except FileNotFoundError:
        raise RuntimeError(f"fsdb2vcd executable not found at: {fsdb2vcd_path}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("fsdb2vcd timed out (300s). FSDB file may be too large.")

    if not os.path.exists(vcd_path):
        raise RuntimeError(f"fsdb2vcd did not produce output file: {vcd_path}")

    return vcd_path


# ---------------------------------------------------------------------------
# WaveformSession — the main stateful API
# ---------------------------------------------------------------------------

class WaveformSession:
    """Stateful waveform debugging session.

    Parse a VCD/FSDB file once, then perform multiple queries efficiently.
    All internal times are in picoseconds (ps).

    Usage:
        session = WaveformSession("/path/to/waveform.vcd")
        signals = session.search_signals("valid")
        snapshot = session.snapshot(95000, signals)
        transactions = session.find_transactions("valid_out", ["result"])
        session.unload()
    """

    def __init__(self, path: str, cache_dir: Optional[str] = None,
                 use_cache: bool = True, fsdb2vcd_path: Optional[str] = None):
        """Load and parse a waveform file.

        Args:
            path: Path to .vcd or .fsdb file
            cache_dir: Directory for pickle cache (default: .waveform_cache next to file)
            use_cache: Whether to use pickle cache for fast reload
            fsdb2vcd_path: Path to fsdb2vcd (auto-detected if None)
        """
        self._vcd: Optional[ParsedVCD] = None
        self._path = os.path.abspath(path)
        self._cache_dir = cache_dir
        self._use_cache = use_cache
        self._fsdb2vcd_path = fsdb2vcd_path
        self._converted_vcd_path: Optional[str] = None

        self._load()

    # ------------------------------------------------------------------
    # Loading / caching
    # ------------------------------------------------------------------

    def _cache_path(self) -> str:
        """Compute cache file path based on file hash."""
        if self._cache_dir:
            cache_dir = self._cache_dir
        else:
            cache_dir = os.path.join(os.path.dirname(self._path), '.waveform_cache')
        os.makedirs(cache_dir, exist_ok=True)

        # Hash based on absolute path + mtime + size
        stat = os.stat(self._path)
        hash_input = f"{self._path}:{stat.st_mtime}:{stat.st_size}".encode()
        file_hash = hashlib.md5(hash_input).hexdigest()[:12]
        base = Path(self._path).stem
        return os.path.join(cache_dir, f"{base}_{file_hash}.pkl")

    def _load(self) -> None:
        """Load waveform: try cache first, then parse."""
        # Try cache
        if self._use_cache:
            cache_path = self._cache_path()
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, 'rb') as f:
                        self._vcd = pickle.load(f)
                    return
                except Exception:
                    pass  # Cache corrupted, fall through to parse

        # Determine file type and parse
        ext = Path(self._path).suffix.lower()
        if ext == '.fsdb':
            vcd_path = fsdb_to_vcd(self._path, fsdb2vcd_path=self._fsdb2vcd_path)
            self._converted_vcd_path = vcd_path
        else:
            vcd_path = self._path

        self._vcd = parse_vcd(vcd_path)

        # Save cache
        if self._use_cache:
            try:
                self.save_cache()
            except Exception:
                pass

    def save_cache(self) -> str:
        """Save parsed data to pickle cache. Returns cache path."""
        if self._vcd is None:
            raise RuntimeError("No waveform loaded")
        cache_path = self._cache_path()
        with open(cache_path, 'wb') as f:
            pickle.dump(self._vcd, f, protocol=pickle.HIGHEST_PROTOCOL)
        return cache_path

    def clear_cache(self) -> None:
        """Remove cache file for this waveform."""
        cache_path = self._cache_path()
        if os.path.exists(cache_path):
            os.remove(cache_path)

    def unload(self) -> None:
        """Unload waveform and free memory. Also clean up converted VCD."""
        self._vcd = None
        if self._converted_vcd_path and os.path.exists(self._converted_vcd_path):
            try:
                os.remove(self._converted_vcd_path)
            except Exception:
                pass
            self._converted_vcd_path = None

    def _ensure_loaded(self) -> ParsedVCD:
        if self._vcd is None:
            raise RuntimeError("No waveform loaded. Call load_waveform first.")
        return self._vcd

    # ------------------------------------------------------------------
    # Basic info
    # ------------------------------------------------------------------

    def info(self) -> Dict[str, Any]:
        """Return basic waveform info."""
        vcd = self._ensure_loaded()
        return {
            "path": self._path,
            "source_format": "fsdb" if self._converted_vcd_path else "vcd",
            "signal_count": len(vcd.signals),
            "module_count": len(vcd.module_hierarchy),
            "modules_with_signals": len(vcd.modules),
            "max_time_ps": vcd.max_time,
            "max_time_ns": vcd.max_time / 1000.0,
            "timescale": vcd.timescale,
            "date": vcd.date,
            "version": vcd.version,
            "modules": vcd.module_hierarchy,
        }

    def list_modules(self) -> List[str]:
        """List all module hierarchy paths."""
        vcd = self._ensure_loaded()
        return list(vcd.module_hierarchy)

    def list_signals(self, module: Optional[str] = None,
                     pattern: Optional[str] = None) -> List[Dict[str, Any]]:
        """List signals, optionally filtered by module and/or name pattern.

        Returns list of {name, width, change_count, module}.
        """
        vcd = self._ensure_loaded()
        results = []

        if module:
            # List signals in a specific module (exact module path match)
            signal_names = vcd.modules.get(module, [])
            # Also check sub-modules
            for mod, sigs in vcd.modules.items():
                if mod.startswith(module + '.'):
                    signal_names.extend(sigs)
        else:
            signal_names = list(vcd.signals.keys())

        for sig in sorted(signal_names):
            if pattern and pattern.lower() not in sig.lower():
                continue
            if sig not in vcd.signals:
                continue
            results.append({
                "name": sig,
                "width": vcd.signal_widths.get(sig, 0),
                "change_count": len(vcd.signals[sig]),
                "module": self._signal_module(sig),
            })

        return results

    def _signal_module(self, signal_name: str) -> str:
        """Extract module path from a signal full name."""
        if '.' in signal_name:
            return signal_name.rsplit('.', 1)[0]
        return "(top)"

    # ------------------------------------------------------------------
    # Signal search & resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _signal_base_name(signal_full: str) -> str:
        """Extract the base name of a signal (last path component, minus bit-select suffix).

        Examples:
          'axi2mem_tb.wdata[31:0]' -> 'wdata'
          'axi2mem_tb.u_dut.clk'   -> 'clk'
          'axi2mem_tb.DATA_WIDTH'   -> 'DATA_WIDTH'
        """
        last = signal_full.rsplit('.', 1)[-1]
        # Remove bit-select suffix like [31:0], [7:0], [0]
        last = re.sub(r'\[\d+:\d+\]$', '', last)
        last = re.sub(r'\[\d+\]$', '', last)
        return last

    def _ranked_search(self, pattern: str) -> List[Tuple[int, int, int, str]]:
        """Search signals and return ranked matches.

        Returns list of (rank, -change_count, path_length, signal_full).
        Lower rank = better match. Sorted by rank, then change count (desc),
        then path length (asc).

        Ranking:
          0: exact full path match (case-sensitive)
          1: base name exact match (case-insensitive)
          2: base name suffix match (base name ends with pattern, or pattern[ )
          3: path component contains pattern (word boundary, case-insensitive)
          4: anywhere in path contains pattern (case-insensitive)
        """
        vcd = self._ensure_loaded()
        pattern_lower = pattern.lower()
        results = []

        for sig in vcd.signals:
            base = self._signal_base_name(sig)
            base_lower = base.lower()
            change_count = len(vcd.signals[sig])
            path_len = len(sig)

            # Rank 0: exact full path
            if sig == pattern:
                results.append((0, -change_count, path_len, sig))
                continue

            # Rank 1: base name exact match (case-insensitive)
            if base_lower == pattern_lower:
                results.append((1, -change_count, path_len, sig))
                continue

            # Rank 2: base name suffix match
            #   - base name ends with pattern (e.g. pattern='valid', base='s1_valid')
            #   - base name starts with pattern followed by [ (bit-select) — already stripped
            #   - base name contains pattern as a suffix with _ separator
            if base_lower.endswith('_' + pattern_lower) or base_lower == pattern_lower:
                results.append((2, -change_count, path_len, sig))
                continue

            # Rank 3: pattern appears as a whole component in path
            # Split path by . and _, check if any component == pattern
            path_components = re.split(r'[._]', sig.lower())
            if pattern_lower in path_components:
                results.append((3, -change_count, path_len, sig))
                continue

            # Rank 4: anywhere in path (case-insensitive substring)
            if pattern_lower in sig.lower():
                results.append((4, -change_count, path_len, sig))
                continue

        results.sort(key=lambda x: (x[0], x[1], x[2]))
        return results

    def search_signals(self, pattern: str, match_mode: str = "auto",
                        exclude_constants: bool = False) -> List[str]:
        """Search signals by pattern.

        match_mode:
          - "auto": ranked search (exact > base name > suffix > component > contains)
          - "exact": exact full path match
          - "suffix": signal base name ends with pattern (supports [31:0] suffixes)
          - "contains": pattern anywhere in signal path (case-insensitive)
          - "regex": regular expression match

        Args:
            pattern: Search pattern
            match_mode: Matching strategy (default: "auto" with relevance ranking)
            exclude_constants: If True, filter out signals with <=1 change (parameters/constants)

        Returns:
            List of matching signal full names, sorted by relevance (best first).
        """
        vcd = self._ensure_loaded()
        all_signals = list(vcd.signals.keys())

        def _filter_constants(sigs: List[str]) -> List[str]:
            if not exclude_constants:
                return sigs
            return [s for s in sigs if len(vcd.signals[s]) > 1]

        if match_mode == "exact":
            return _filter_constants([s for s in all_signals if s == pattern])

        if match_mode == "suffix":
            # Match by base name suffix (supports signals with [31:0] suffix)
            pattern_lower = pattern.lower()
            matches = []
            for s in all_signals:
                base = self._signal_base_name(s).lower()
                if base.endswith(pattern_lower) or base == pattern_lower:
                    matches.append(s)
            # Sort by change count (desc), then path length (asc)
            matches.sort(key=lambda s: (-len(vcd.signals[s]), len(s)))
            return _filter_constants(matches)

        if match_mode == "contains":
            matches = [s for s in all_signals if pattern.lower() in s.lower()]
            matches.sort(key=lambda s: (-len(vcd.signals[s]), len(s)))
            return _filter_constants(matches)

        if match_mode == "regex":
            try:
                regex = re.compile(pattern, re.IGNORECASE)
                matches = [s for s in all_signals if regex.search(s)]
                matches.sort(key=lambda s: (-len(vcd.signals[s]), len(s)))
                return _filter_constants(matches)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {e}")

        # auto mode: use ranked search
        ranked = self._ranked_search(pattern)
        result = [r[3] for r in ranked]
        return _filter_constants(result)

    def resolve_signal(self, name: str) -> Optional[str]:
        """Resolve a signal name to its full path.

        Uses ranked matching: exact > base name > suffix > component > contains.
        Supports signals with bit-select suffixes like wdata[31:0].

        Returns the best match or None.
        """
        ranked = self._ranked_search(name)
        if ranked:
            return ranked[0][3]
        return None

    # ------------------------------------------------------------------
    # Time queries
    # ------------------------------------------------------------------

    def snapshot(self, time_ps: int, signals: List[str]) -> Dict[str, Any]:
        """Get signal values at a specific time point.

        Args:
            time_ps: Time in picoseconds
            signals: List of signal names (short names auto-resolved)

        Returns:
            {time_ps, time_ns, signals: {name: {bin, hex, dec}}}
        """
        vcd = self._ensure_loaded()
        result = {}

        for name in signals:
            full = self.resolve_signal(name)
            if full is None:
                result[name] = {"error": f"signal '{name}' not found"}
                continue
            val = binary_search_value(vcd.signals[full], time_ps)
            width = vcd.signal_widths.get(full, len(val) if val else 0)
            result[name] = format_signal_value(val, width)

        return {
            "time_ps": time_ps,
            "time_ns": time_ps / 1000.0,
            "signals": result,
        }

    def watch_signals(self, signals: List[str], trigger: Optional[str] = None,
                      time_window: Optional[List[int]] = None,
                      max_events: int = 10) -> List[Dict[str, Any]]:
        """Track signal values over time, with optional trigger and time window.

        Modes:
          - trigger specified: report on rising edge of trigger signal
          - no trigger, no time_window: report on every change of first signal
          - time_window specified: report all changes within [start, end]

        Args:
            signals: Signal names to watch
            trigger: Trigger signal name (rising edge)
            time_window: [start_ps, end_ps] time range
            max_events: Maximum number of events to return

        Returns:
            List of {time_ps, time_ns, signals: {name: {bin, hex, dec}}}
        """
        vcd = self._ensure_loaded()

        # Resolve all watch signals
        resolved = {}
        for name in signals:
            full = self.resolve_signal(name)
            if full:
                resolved[name] = full

        if not resolved:
            return []

        # Determine source signal for event timing
        trigger_full = self.resolve_signal(trigger) if trigger else None
        if trigger and not trigger_full:
            raise ValueError(f"trigger signal '{trigger}' not found")

        source_signal = trigger_full if trigger_full else list(resolved.values())[0]
        if source_signal not in vcd.signals:
            return []

        changes = vcd.signals[source_signal]
        events = []
        prev_val = None

        tw_start = time_window[0] if time_window else None
        tw_end = time_window[1] if time_window else None

        for change in changes:
            # Time window filter
            if tw_start is not None and change.time < tw_start:
                prev_val = change.value
                continue
            if tw_end is not None and change.time > tw_end:
                break

            # Edge detection
            if trigger_full:
                # Only rising edge (0 -> 1)
                if not (prev_val is not None and prev_val == '0' and change.value == '1'):
                    prev_val = change.value
                    continue
            else:
                # Every change (skip first to establish baseline)
                if prev_val is None:
                    prev_val = change.value
                    continue

            # Collect all watch signal values at this time
            watch_vals = {}
            for short_name, full_path in resolved.items():
                val = binary_search_value(vcd.signals[full_path], change.time)
                width = vcd.signal_widths.get(full_path, len(val) if val else 0)
                watch_vals[short_name] = format_signal_value(val, width)

            events.append({
                "time_ps": change.time,
                "time_ns": change.time / 1000.0,
                "signals": watch_vals,
            })

            prev_val = change.value

        return events[-max_events:]

    def next_edge(self, signal: str, from_time: int,
                  edge: str = "rising") -> Optional[Dict[str, Any]]:
        """Find the next edge (rising/falling) of a signal after from_time.

        Args:
            signal: Signal name
            from_time: Start searching from this time (ps)
            edge: "rising" (0->1), "falling" (1->0), or "both"

        Returns:
            {time_ps, time_ns, edge, from_value, to_value} or None
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            raise ValueError(f"signal '{signal}' not found")

        changes = vcd.signals[full]
        prev_val = None

        for change in changes:
            if change.time <= from_time:
                prev_val = change.value
                continue

            if prev_val is not None:
                is_rising = prev_val in ('0', 'z', 'x') and change.value == '1'
                is_falling = prev_val == '1' and change.value in ('0', 'z', 'x')

                if (edge == "rising" and is_rising) or \
                   (edge == "falling" and is_falling) or \
                   (edge == "both" and (is_rising or is_falling)):
                    return {
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": "rising" if is_rising else "falling",
                        "from_value": prev_val,
                        "to_value": change.value,
                    }

            prev_val = change.value

        return None

    def prev_edge(self, signal: str, from_time: int,
                  edge: str = "rising") -> Optional[Dict[str, Any]]:
        """Find the previous edge (rising/falling) of a signal before from_time.

        Returns {time_ps, time_ns, edge, from_value, to_value} or None.
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            raise ValueError(f"signal '{signal}' not found")

        changes = vcd.signals[full]
        result = None
        prev_val = None

        for change in changes:
            if change.time >= from_time:
                break

            if prev_val is not None:
                is_rising = prev_val in ('0', 'z', 'x') and change.value == '1'
                is_falling = prev_val == '1' and change.value in ('0', 'z', 'x')

                if (edge == "rising" and is_rising) or \
                   (edge == "falling" and is_falling) or \
                   (edge == "both" and (is_rising or is_falling)):
                    result = {
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": "rising" if is_rising else "falling",
                        "from_value": prev_val,
                        "to_value": change.value,
                    }

            prev_val = change.value

        return result

    def find_edges(self, signal: str, edge: str = "both",
                   max_n: int = 100) -> List[Dict[str, Any]]:
        """Find all edges of a signal.

        Returns list of {time_ps, time_ns, edge, from_value, to_value}.
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            raise ValueError(f"signal '{signal}' not found")

        changes = vcd.signals[full]
        edges = []
        prev_val = None

        for change in changes:
            if prev_val is not None:
                is_rising = prev_val in ('0', 'z', 'x') and change.value == '1'
                is_falling = prev_val == '1' and change.value in ('0', 'z', 'x')

                if (edge == "rising" and is_rising) or \
                   (edge == "falling" and is_falling) or \
                   (edge == "both" and (is_rising or is_falling)):
                    edges.append({
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": "rising" if is_rising else "falling",
                        "from_value": prev_val,
                        "to_value": change.value,
                    })
                    if len(edges) >= max_n:
                        break

            prev_val = change.value

        return edges

    # ------------------------------------------------------------------
    # Transaction-level analysis
    # ------------------------------------------------------------------

    def find_transactions(self, valid_signal: str, data_signals: List[str],
                          ready_signal: Optional[str] = None,
                          max_n: int = 10) -> List[Dict[str, Any]]:
        """Find valid-ready transactions and extract data values.

        A transaction starts when valid rises (0->1) and ends when:
          - ready is high at the same time (combinational ready), or
          - ready rises while valid is high (registered ready), or
          - valid falls (timeout/incomplete, if no ready)

        If no ready_signal, each valid high pulse is one transaction.

        Args:
            valid_signal: Name of valid signal
            data_signals: Names of data signals to capture at transaction start
            ready_signal: Name of ready signal (optional)
            max_n: Maximum number of transactions to return

        Returns:
            List of transaction dicts: {index, start_time, end_time, duration,
                                         data: {name: {bin, hex, dec}}, complete}
        """
        vcd = self._ensure_loaded()

        valid_full = self.resolve_signal(valid_signal)
        if valid_full is None:
            raise ValueError(f"valid signal '{valid_signal}' not found")

        ready_full = self.resolve_signal(ready_signal) if ready_signal else None

        # Resolve data signals
        resolved_data = {}
        for name in data_signals:
            full = self.resolve_signal(name)
            if full:
                resolved_data[name] = full

        valid_changes = vcd.signals[valid_full]
        transactions = []
        in_transaction = False
        tx_start = 0
        tx_data = {}

        for i, change in enumerate(valid_changes):
            if not in_transaction:
                # Look for rising edge (0 -> 1)
                if change.value == '1':
                    # Check previous value was 0 (or x/z treated as non-1)
                    if i == 0 or valid_changes[i-1].value != '1':
                        in_transaction = True
                        tx_start = change.time

                        # Capture data values at transaction start
                        tx_data = {}
                        for short_name, full_path in resolved_data.items():
                            val = binary_search_value(vcd.signals[full_path], tx_start)
                            width = vcd.signal_widths.get(full_path, len(val) if val else 0)
                            tx_data[short_name] = format_signal_value(val, width)
            else:
                # In transaction: look for valid falling or ready assertion
                if change.value != '1':
                    # Valid fell — transaction ends
                    end_time = change.time
                    complete = True

                    # If ready exists, check if ready was ever high during transaction
                    if ready_full:
                        ready_val = binary_search_value(vcd.signals[ready_full], end_time - 1)
                        complete = (ready_val == '1')

                    transactions.append({
                        "index": len(transactions),
                        "start_time_ps": tx_start,
                        "start_time_ns": tx_start / 1000.0,
                        "end_time_ps": end_time,
                        "end_time_ns": end_time / 1000.0,
                        "duration_ps": end_time - tx_start,
                        "duration_ns": (end_time - tx_start) / 1000.0,
                        "data": tx_data,
                        "complete": complete,
                    })
                    in_transaction = False

                    if len(transactions) >= max_n:
                        break
                elif ready_full:
                    # Check if ready rose at this exact time while valid is high
                    ready_val_at = binary_search_value(vcd.signals[ready_full], change.time)
                    if ready_val_at == '1':
                        # Ready asserted — transaction completes at this time
                        end_time = change.time
                        transactions.append({
                            "index": len(transactions),
                            "start_time_ps": tx_start,
                            "start_time_ns": tx_start / 1000.0,
                            "end_time_ps": end_time,
                            "end_time_ns": end_time / 1000.0,
                            "duration_ps": end_time - tx_start,
                            "duration_ns": (end_time - tx_start) / 1000.0,
                            "data": tx_data,
                            "complete": True,
                        })
                        in_transaction = False

                        if len(transactions) >= max_n:
                            break

        # Handle transaction still in progress at end of simulation
        if in_transaction:
            end_time = vcd.max_time
            transactions.append({
                "index": len(transactions),
                "start_time_ps": tx_start,
                "start_time_ns": tx_start / 1000.0,
                "end_time_ps": end_time,
                "end_time_ns": end_time / 1000.0,
                "duration_ps": end_time - tx_start,
                "duration_ns": (end_time - tx_start) / 1000.0,
                "data": tx_data,
                "complete": False,
            })

        return transactions

    def compare_transaction_fields(self, transactions: List[Dict[str, Any]],
                                   expected_field: str,
                                   actual_field: str) -> List[Dict[str, Any]]:
        """Compare two fields across all transactions, find mismatches.

        Args:
            transactions: List of transaction dicts from find_transactions
            expected_field: Name of data field with expected values
            actual_field: Name of data field with actual values

        Returns:
            List of {index, start_time, expected, actual, match} for mismatches
        """
        mismatches = []
        for tx in transactions:
            expected = tx.get("data", {}).get(expected_field, {})
            actual = tx.get("data", {}).get(actual_field, {})

            expected_hex = expected.get("hex", expected.get("bin", "N/A"))
            actual_hex = actual.get("hex", actual.get("bin", "N/A"))

            match = (expected_hex == actual_hex)
            if not match:
                mismatches.append({
                    "index": tx["index"],
                    "start_time_ps": tx["start_time_ps"],
                    "start_time_ns": tx["start_time_ns"],
                    "expected": expected,
                    "actual": actual,
                    "expected_hex": expected_hex,
                    "actual_hex": actual_hex,
                    "match": False,
                })

        return mismatches

    # ------------------------------------------------------------------
    # ASCII waveform rendering
    # ------------------------------------------------------------------

    def render_ascii(self, signals: List[str], time_start: int,
                     time_end: int, width: int = 80) -> str:
        """Render ASCII waveform diagram for given signals and time range.

        Single-bit signals:  ___/‾‾‾\\___ style
        Multi-bit signals:   bus value changes shown as ==XX== with value labels

        Args:
            signals: List of signal names
            time_start: Start time (ps)
            time_end: End time (ps)
            width: Character width of the waveform (default 80)

        Returns:
            Multi-line string with ASCII waveform
        """
        vcd = self._ensure_loaded()

        if time_end <= time_start:
            return "Error: time_end must be greater than time_start"

        time_range = time_end - time_start
        lines = []

        # Time scale header
        scale_marks = self._render_time_scale(time_start, time_end, width)
        lines.append(scale_marks)

        for sig_name in signals:
            full = self.resolve_signal(sig_name)
            if full is None:
                lines.append(f"{sig_name:<20} [signal not found]")
                continue

            sig_width = vcd.signal_widths.get(full, 1)
            changes = vcd.signals[full]

            if sig_width == 1:
                wave_line = self._render_single_bit(full, changes, time_start, time_end, width)
            else:
                wave_line = self._render_multi_bit(full, changes, time_start, time_end, width)

            # Label + waveform
            display_name = sig_name if len(sig_name) <= 18 else sig_name[-18:]
            lines.append(f"{display_name:<20} {wave_line}")

        return '\n'.join(lines)

    def _render_time_scale(self, start: int, end: int, width: int) -> str:
        """Render time scale markers."""
        duration = end - start
        # Choose reasonable tick spacing
        tick_count = min(5, width // 15)
        if tick_count < 2:
            tick_count = 2

        total_width = 20 + width
        scale_line = [" "] * total_width  # Use list for mutable insertion

        for i in range(tick_count + 1):
            t = start + (duration * i // tick_count)
            t_ns = t / 1000.0
            # Choose compact format: ns for <1000ns, us for >=1000ns
            if t_ns >= 1000:
                label = f"{t_ns/1000:.1f}us"
            elif t_ns >= 100:
                label = f"{t_ns:.0f}ns"
            else:
                label = f"{t_ns:.1f}ns"

            pos = 20 + (width * i // tick_count)
            # Insert label if it fits
            if pos + len(label) <= total_width:
                for j, ch in enumerate(label):
                    scale_line[pos + j] = ch

        return ''.join(scale_line)[:total_width]

    def _render_single_bit(self, full_name: str, changes: List[SignalChange],
                            start: int, end: int, width: int) -> str:
        """Render single-bit signal as ___/‾‾‾\\___ waveform."""
        # Get initial value at start time
        initial_val = binary_search_value(changes, start)
        if initial_val is None:
            initial_val = 'x'

        # Build waveform character by character
        wave = []
        prev_val = initial_val

        for col in range(width):
            t = start + (end - start) * col // width
            val = binary_search_value(changes, t)
            if val is None:
                val = 'x'

            if val == prev_val:
                # Same value: draw flat line
                if val == '1':
                    wave.append('‾')
                elif val == '0':
                    wave.append('_')
                else:
                    wave.append('x')
            else:
                # Value changed: draw edge
                if prev_val == '0' and val == '1':
                    wave.append('/')
                elif prev_val == '1' and val == '0':
                    wave.append('\\')
                else:
                    wave.append('x')

            prev_val = val

        return ''.join(wave)

    def _render_multi_bit(self, full_name: str, changes: List[SignalChange],
                          start: int, end: int, width: int) -> str:
        """Render multi-bit signal bus with value labels at change points."""
        initial_val = binary_search_value(changes, start)
        wave = []
        prev_val = initial_val
        label_positions = []  # (col, value_hex)

        for col in range(width):
            t = start + (end - start) * col // width
            val = binary_search_value(changes, t)

            if val == prev_val:
                wave.append('=')
            else:
                # Value changed
                wave.append('X')
                if val and all(c in '01' for c in val):
                    hex_val = value_to_hex(val)
                    if hex_val:
                        label_positions.append((col, hex_val))

            prev_val = val

        # Insert value labels
        result = ''.join(wave)
        for col, label in label_positions:
            insert_pos = col + 1
            if insert_pos + len(label) <= width:
                result = result[:insert_pos] + label + result[insert_pos + len(label):]

        return result[:width]

    # ------------------------------------------------------------------
    # Validation & checking
    # ------------------------------------------------------------------

    def check_signal_value(self, signal: str, expected_value: str,
                           at_time: int) -> Dict[str, Any]:
        """Check if a signal equals expected value at a specific time.

        Args:
            signal: Signal name
            expected_value: Expected value (binary, hex with 0x, or decimal)
            at_time: Time to check (ps)

        Returns:
            {signal, time_ps, expected, actual, match, details}
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            return {"signal": signal, "error": f"signal '{signal}' not found"}

        actual = binary_search_value(vcd.signals[full], at_time)
        width = vcd.signal_widths.get(full, len(actual) if actual else 0)

        # Normalize expected value to binary for comparison
        expected_bin = self._normalize_value(expected_value, width)

        match = (actual == expected_bin) if actual and expected_bin else False

        return {
            "signal": signal,
            "signal_full": full,
            "time_ps": at_time,
            "time_ns": at_time / 1000.0,
            "expected": expected_value,
            "expected_bin": expected_bin,
            "actual": actual,
            "actual_formatted": format_signal_value(actual, width),
            "match": match,
            "width": width,
        }

    def _normalize_value(self, value: str, width: int) -> Optional[str]:
        """Normalize a value (bin/hex/dec) to binary string."""
        value = value.strip().lower()

        if value.startswith('0x'):
            # Hex
            hex_str = value[2:]
            try:
                int_val = int(hex_str, 16)
                return format(int_val, f'0{width}b') if width > 0 else bin(int_val)[2:]
            except ValueError:
                return None

        if value.startswith('0b'):
            # Binary
            return value[2:]

        if all(c in '01' for c in value):
            # Looks like binary
            return value

        # Try decimal
        try:
            int_val = int(value)
            return format(int_val, f'0{width}b') if width > 0 else bin(int_val)[2:]
        except ValueError:
            return None

    def find_signal_mismatch(self, signal_a: str, signal_b: str,
                              time_window: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        """Find times when two signals have different values.

        Args:
            signal_a: First signal name
            signal_b: Second signal name
            time_window: [start, end] optional filter

        Returns:
            List of {time_ps, time_ns, value_a, value_b} for mismatches
        """
        vcd = self._ensure_loaded()

        full_a = self.resolve_signal(signal_a)
        full_b = self.resolve_signal(signal_b)

        if full_a is None:
            raise ValueError(f"signal '{signal_a}' not found")
        if full_b is None:
            raise ValueError(f"signal '{signal_b}' not found")

        changes_a = vcd.signals[full_a]
        changes_b = vcd.signals[full_b]

        # Merge all change times
        all_times = set()
        for c in changes_a:
            all_times.add(c.time)
        for c in changes_b:
            all_times.add(c.time)

        tw_start = time_window[0] if time_window else 0
        tw_end = time_window[1] if time_window else vcd.max_time

        mismatches = []
        prev_a = None
        prev_b = None

        for t in sorted(all_times):
            if t < tw_start or t > tw_end:
                continue

            val_a = binary_search_value(changes_a, t)
            val_b = binary_search_value(changes_b, t)

            if val_a != val_b and val_a is not None and val_b is not None:
                # Only report if this is a new mismatch (not continuing)
                if prev_a != val_a or prev_b != val_b or not mismatches:
                    mismatches.append({
                        "time_ps": t,
                        "time_ns": t / 1000.0,
                        "value_a": val_a,
                        "value_b": val_b,
                        "value_a_hex": value_to_hex(val_a),
                        "value_b_hex": value_to_hex(val_b),
                    })

            prev_a = val_a
            prev_b = val_b

        return mismatches

    def check_valid_ready_protocol(self, valid_signal: str,
                                    ready_signal: str) -> List[Dict[str, Any]]:
        """Check valid-ready protocol compliance.

        Detects:
          - valid deasserted before ready (incomplete transaction)
          - valid changes while ready is asserted (data should be stable)
          - X/Z values on valid or ready during active transaction

        Args:
            valid_signal: Valid signal name
            ready_signal: Ready signal name

        Returns:
            List of {time_ps, time_ns, type, description} violations
        """
        vcd = self._ensure_loaded()

        valid_full = self.resolve_signal(valid_signal)
        ready_full = self.resolve_signal(ready_signal)

        if valid_full is None:
            raise ValueError(f"valid signal '{valid_signal}' not found")
        if ready_full is None:
            raise ValueError(f"ready signal '{ready_signal}' not found")

        valid_changes = vcd.signals[valid_full]
        ready_changes = vcd.signals[ready_full]

        violations = []
        in_transaction = False
        tx_start = 0
        ready_seen = False

        for i, change in enumerate(valid_changes):
            if not in_transaction:
                if change.value == '1':
                    if i == 0 or valid_changes[i-1].value != '1':
                        in_transaction = True
                        tx_start = change.time
                        ready_seen = False

                        # Check for X/Z on valid
                        if change.value in ('x', 'z'):
                            violations.append({
                                "time_ps": change.time,
                                "time_ns": change.time / 1000.0,
                                "type": "unknown_valid",
                                "description": f"valid has X/Z value ({change.value}) at transaction start",
                            })
            else:
                if change.value != '1':
                    # Valid deasserted — check if ready was ever high during transaction
                    # Check ready value just before valid deasserts (covers ready that
                    # went high between valid change events)
                    ready_before = binary_search_value(ready_changes, max(0, change.time - 1))
                    ready_was_high = ready_seen or (ready_before == '1')

                    if not ready_was_high:
                        violations.append({
                            "time_ps": change.time,
                            "time_ns": change.time / 1000.0,
                            "type": "incomplete_transaction",
                            "description": f"valid deasserted at {change.time}ps without ready "
                                          f"(transaction started at {tx_start}ps, "
                                          f"duration {change.time - tx_start}ps)",
                            "transaction_start": tx_start,
                            "transaction_duration": change.time - tx_start,
                        })
                    in_transaction = False
                elif change.value in ('x', 'z'):
                    violations.append({
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "type": "unknown_valid_during_tx",
                        "description": f"valid has X/Z value ({change.value}) during active transaction",
                    })

            # Check ready at this time
            if in_transaction:
                ready_val = binary_search_value(ready_changes, change.time)
                if ready_val == '1':
                    ready_seen = True
                elif ready_val in ('x', 'z'):
                    violations.append({
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "type": "unknown_ready",
                        "description": f"ready has X/Z value ({ready_val}) during active transaction",
                    })

        return violations


# ---------------------------------------------------------------------------
# Convenience: auto-discover signals (legacy compatibility)
# ---------------------------------------------------------------------------

DEBUG_HINTS = {
    'common': [
        'clk', 'rst_n', 'mode',
        'valid', 'valid_in', 'valid_out', 'o_valid',
        'result', 'idle', 'o_idle',
        'start', 'done', 'ready',
        'a', 'b', 'input', 'output',
    ],
    'mode_a': [
        'state_q', 'state',
        's1_valid', 's2_valid', 's3_valid',
        's4_valid', 's5_valid',
        'overflow', 'underflow',
        'sum', 'acc', 'accum',
        'norm', 'normalized',
    ],
    'mode_b': [
        'state_q', 'state',
        's1_valid', 's2_valid',
        'sum', 'acc', 'accum',
    ],
}


def detect_mode_at_time(session: WaveformSession, time_ps: int) -> str:
    """Detect the mode signal value at a given time and infer the current mode.

    Legacy compatibility function. Returns "01" for mode_a, "10" for mode_b.
    """
    mode_path = session.resolve_signal('mode')
    if not mode_path:
        return "01"
    vcd = session._ensure_loaded()
    val = binary_search_value(vcd.signals[mode_path], time_ps)
    if val and any(c not in '01' for c in val):
        # Non-pure binary (contains x, z) -> default mode 01
        return "01"
    if val == "10":
        return "10"
    return "01"  # default


def auto_discover_signals(session: WaveformSession, mode_hint: str = "01") -> List[str]:
    """Auto-discover key debug signals based on common naming patterns.
    Legacy compatibility function.
    """
    hints = DEBUG_HINTS['common'] + (DEBUG_HINTS['mode_a'] if mode_hint == "01" else DEBUG_HINTS['mode_b'])
    discovered = []
    for hint in hints:
        found = session.resolve_signal(hint)
        if found:
            discovered.append(found)
    return discovered
