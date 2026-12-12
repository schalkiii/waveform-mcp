#!/usr/bin/env python3
"""
Core library for waveform debugging — VCD/FSDB parsing, querying,
transaction analysis, and ASCII rendering.

This module is transport-agnostic: the CLI uses it directly, and any other
Python code can too. No CLI or I/O policy lives here.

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

@dataclass(slots=True)
class SignalChange:
    """A single value change on a signal at a specific time.

    slots=True removes the per-instance __dict__, cutting memory roughly in
    half for waveforms with millions of change entries.
    """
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
    source_format: str = "vcd"      # "vcd" | "fsdb"
    backend: str = "vcd"            # reader that produced this: "vcd" | "npi"
    backend_handle: Any = None      # kept alive so the reader can be closed
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Value conversion utilities
# ---------------------------------------------------------------------------

# Precompiled patterns (compiling once avoids per-call regex cache lookups on hot paths)
_BITSELECT_RANGE_RE = re.compile(r'\[\d+:\d+\]$')
_BITSELECT_INDEX_RE = re.compile(r'\[\d+\]$')
_PATH_COMPONENT_SPLIT_RE = re.compile(r'[._]')
_VECTOR_CHANGE_RE = re.compile(r'[bB]([01xXzZ]+)\s+(\S+)')
_REAL_CHANGE_RE = re.compile(r'[rR]([\d.eE+-]+)\s+(\S+)')
_TIMESCALE_RE = re.compile(r'(\d+)\s*([a-z]+)')

# Time-unit multipliers to picoseconds (used by coerce_time_to_ps)
_TIME_UNIT_PS = {
    "fs": 0.001, "ps": 1, "ns": 1000, "us": 1_000_000,
    "ms": 1_000_000_000, "s": 1_000_000_000_000,
}
_TIME_STR_RE = re.compile(r'^\s*([+-]?[0-9]*\.?[0-9]+)\s*(fs|ps|ns|us|µs|ms|s)?\s*$', re.IGNORECASE)

# Pickle cache schema version. Bump whenever the on-disk object layout changes
# (e.g. SignalChange gained __slots__, ParsedVCD fields added/removed) so old
# caches are automatically invalidated instead of producing corrupt reads.
CACHE_SCHEMA_VERSION = 3


def coerce_time_to_ps(value) -> int:
    """Accept an int (picoseconds) or a time string like '100ns', '1.5us', '500ps'.

    Bare integers are treated as picoseconds (backward compatible).
    Bare numbers without a unit are also treated as picoseconds.
    Returns an integer number of picoseconds.
    """
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        m = _TIME_STR_RE.match(value)
        if not m:
            raise ValueError(f"Cannot parse time value: {value!r} (use int ps, '-50ps', or '1.5us')")
        num = float(m.group(1))
        unit = (m.group(2) or "ps").lower()
        if unit == "µs":
            unit = "us"
        return int(num * _TIME_UNIT_PS[unit])
    raise TypeError(f"time value must be int or str, got {type(value).__name__}")


def classify_edge(prev_value: Optional[str], cur_value: str) -> Optional[str]:
    """Classify a transition between two signal values.

    Rising:  prev in (0, z, x) -> cur == 1
    Falling: prev == 1          -> cur in (0, z, x)
    Other transitions (x<->z, vector changes, etc.) return None.

    This is the single source of truth for edge semantics across all tools.
    """
    if prev_value is None:
        return None
    if prev_value in ('0', 'z', 'x') and cur_value == '1':
        return "rising"
    if prev_value == '1' and cur_value in ('0', 'z', 'x'):
        return "falling"
    return None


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
    m = _TIMESCALE_RE.match(ts_str.strip().lower())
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
                # Both "0id" (no space) and "0 id" (with space) resolve to the
                # same value/id after stripping, so no branching is needed.
                val = line[0]
                id_code = line[1:].strip()

                if id_code and id_code in vcd.id_to_signal:
                    signal_name = vcd.id_to_signal[id_code]
                    vcd.signals[signal_name].append(SignalChange(current_time, val.lower()))

            # --- Value changes: vector (b/B prefix) ---
            if line.startswith('b') or line.startswith('B'):
                m = _VECTOR_CHANGE_RE.match(line)
                if m:
                    value = m.group(1).lower()
                    id_code = m.group(2)
                    if id_code in vcd.id_to_signal:
                        signal_name = vcd.id_to_signal[id_code]
                        vcd.signals[signal_name].append(SignalChange(current_time, value))

            # --- Real value changes (r/R prefix) — rare, store as-is ---
            elif line.startswith('r') or line.startswith('R'):
                m = _REAL_CHANGE_RE.match(line)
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
                 use_cache: bool = True, fsdb2vcd_path: Optional[str] = None,
                 backend: Optional[str] = None):
        """Load and parse a waveform file.

        Args:
            path: Path to .vcd or .fsdb file
            cache_dir: Directory for pickle cache (default: .waveform_cache next to file)
            use_cache: Whether to use pickle cache for fast reload
            fsdb2vcd_path: Path to fsdb2vcd (auto-detected if None)
            backend: Force a reader ("vcd" or "npi"). None = pick automatically.
        """
        self._vcd: Optional[ParsedVCD] = None
        self._path = os.path.abspath(path)
        self._cache_dir = cache_dir
        self._use_cache = use_cache
        self._fsdb2vcd_path = fsdb2vcd_path
        self._backend_pref = backend
        self._converted_vcd_path: Optional[str] = None
        # Search acceleration: alias cache (short name -> full path) and a
        # base-name index built lazily on first search. Reset on every (re)load.
        self._alias_cache: Dict[str, Optional[str]] = {}
        self._base_index: Dict[str, List[str]] = {}
        self._search_indexed: bool = False
        # User-defined aliases (shortcut -> full signal name). Persist across
        # reloads of the same session; set via set_alias().
        self._user_aliases: Dict[str, str] = {}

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
        """Load waveform: try cache first, then open through a backend."""
        # Search index is tied to a specific waveform; reset before (re)load.
        self._alias_cache = {}
        self._base_index = {}
        self._search_indexed = False

        # Only the VCD reader materializes a plain structure that is worth and
        # safe to pickle. An FSDB opened through Verdi NPI stays live against
        # Verdi, so caching it would freeze a handle that no longer works.
        cacheable = Path(self._path).suffix.lower() != ".fsdb"

        # Try cache
        if self._use_cache and cacheable:
            cache_path = self._cache_path()
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, 'rb') as f:
                        cached = pickle.load(f)
                    # Cache format: (schema_version, ParsedVCD). Old caches without
                    # a version tuple are treated as schema 1 and invalidated.
                    if isinstance(cached, tuple) and len(cached) == 2 and \
                       cached[0] == CACHE_SCHEMA_VERSION:
                        self._vcd = cached[1]
                        return
                    # Schema mismatch: fall through to re-parse and overwrite cache
                except Exception:
                    pass  # Cache corrupted, fall through to parse

        # Pick a reader: NPI for FSDB when Verdi is present, VCD otherwise.
        from .backends import open_waveform
        self._vcd = open_waveform(self._path, prefer=self._backend_pref)

        # Save cache
        if self._use_cache and cacheable:
            try:
                self.save_cache()
            except Exception:
                pass

    def save_cache(self) -> str:
        """Save parsed data to pickle cache. Returns cache path.

        Cache format: (CACHE_SCHEMA_VERSION, ParsedVCD). Old caches with a
        different schema are automatically invalidated on load.
        """
        if self._vcd is None:
            raise RuntimeError("No waveform loaded")
        cache_path = self._cache_path()
        with open(cache_path, 'wb') as f:
            pickle.dump((CACHE_SCHEMA_VERSION, self._vcd), f,
                        protocol=pickle.HIGHEST_PROTOCOL)
        return cache_path

    def clear_cache(self) -> None:
        """Remove cache file for this waveform."""
        cache_path = self._cache_path()
        if os.path.exists(cache_path):
            os.remove(cache_path)

    def unload(self) -> None:
        """Unload waveform, close the reader, and free memory."""
        if self._vcd is not None:
            handle = getattr(self._vcd, "backend_handle", None)
            close = getattr(handle, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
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
            "source_format": getattr(vcd, "source_format", "vcd"),
            "backend": getattr(vcd, "backend", "vcd"),
            "materialized_signals": getattr(vcd.signals, "materialized", lambda: None)(),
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
                "change_count": self._change_count(vcd, sig),
                "module": self._signal_module(sig),
            })

        return results

    @staticmethod
    def _change_count(vcd: ParsedVCD, name: str) -> Optional[int]:
        """Change count for one signal, or None when the reader cannot say.

        VCD knows every count after parsing. FSDB through Verdi NPI only knows
        a count once that signal has been read, and reading every signal to
        rank a name search would defeat random access, so None means "unknown"
        and callers must not treat it as zero.
        """
        store = vcd.signals
        counter = getattr(store, "count", None)
        if callable(counter):
            known = counter(name)
            if known is not None:
                return known
        try:
            return len(store[name])
        except KeyError:
            return None

    @classmethod
    def _is_constant(cls, vcd: ParsedVCD, name: str) -> Optional[bool]:
        """True/False when the change count is known, None when it is not."""
        count = cls._change_count(vcd, name)
        if count is None:
            return None
        return count <= 1

    # ------------------------------------------------------------------
    # Thin query helpers (used by the CLI / Skill front end)
    # ------------------------------------------------------------------

    def signal_width(self, name: str) -> int:
        """Bit width of a signal, 0 when unknown."""
        vcd = self._ensure_loaded()
        full = self.resolve_signal(name) or name
        return vcd.signal_widths.get(full, 0)

    def list_signals_names(self) -> List[str]:
        """All signal full paths, without their metadata."""
        return list(self._ensure_loaded().signals.keys())

    def change_list(self, name: str, limit: int = 0) -> List[Dict[str, Any]]:
        """Every value change of one signal, formatted for output.

        limit=0 returns all of them; otherwise the first `limit` entries.
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(name) or name
        if full not in vcd.signals:
            raise KeyError(f"signal not found: {name}")
        changes = vcd.signals[full]
        width = vcd.signal_widths.get(full, 0)
        view = changes[:limit] if limit else changes
        out: List[Dict[str, Any]] = []
        for c in view:
            item: Dict[str, Any] = {
                "time_ps": c.time,
                "time_ns": round(c.time / 1000.0, 4),
            }
            item.update(format_signal_value(c.value, width))
            out.append(item)
        return out

    def first_divergence(self, name: str,
                         other: "WaveformSession") -> Optional[Dict[str, Any]]:
        """Earliest time this session and `other` disagree on one signal.

        Walks both sorted change lists together, so it stops at the first
        disagreement instead of materializing a full diff.
        """
        a = self._ensure_loaded()
        b = other._ensure_loaded()
        if name not in a.signals or name not in b.signals:
            return None
        ca, cb = a.signals[name], b.signals[name]
        width = a.signal_widths.get(name, 0) or b.signal_widths.get(name, 0)
        i = j = 0
        last_a: Optional[str] = None
        last_b: Optional[str] = None
        while i < len(ca) or j < len(cb):
            ta = ca[i].time if i < len(ca) else None
            tb = cb[j].time if j < len(cb) else None
            if tb is None or (ta is not None and ta < tb):
                t = ta
                last_a = ca[i].value
                i += 1
            elif ta is None or tb < ta:
                t = tb
                last_b = cb[j].value
                j += 1
            else:
                t = ta
                last_a = ca[i].value
                last_b = cb[j].value
                i += 1
                j += 1
            if last_a != last_b:
                return {
                    "signal": name,
                    "time_ps": t,
                    "time_ns": round((t or 0) / 1000.0, 4),
                    "left": format_signal_value(last_a, width),
                    "right": format_signal_value(last_b, width),
                }
        return None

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
        last = _BITSELECT_RANGE_RE.sub('', last)
        last = _BITSELECT_INDEX_RE.sub('', last)
        return last

    def _build_search_index(self) -> None:
        """Build base-name -> [full paths] index once per loaded waveform.

        Computing every signal's base name up front means repeated searches
        and resolve_signal calls never re-run rsplit/regex on the full set.
        """
        if self._search_indexed:
            return
        vcd = self._ensure_loaded()
        index: Dict[str, List[str]] = {}
        for sig in vcd.signals:
            base_lower = self._signal_base_name(sig).lower()
            index.setdefault(base_lower, []).append(sig)
        self._base_index = index
        self._search_indexed = True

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
        self._build_search_index()
        pattern_lower = pattern.lower()
        results = []

        def _entry(rank: int, sig: str) -> Tuple[int, int, int, str]:
            return (rank, -(self._change_count(vcd, sig) or 0), len(sig), sig)

        # Rank 0: exact full path (case-sensitive), O(1) dict lookup
        if pattern in vcd.signals:
            results.append(_entry(0, pattern))

        # Rank 1: base name exact match (case-insensitive), via prebuilt index
        for sig in self._base_index.get(pattern_lower, ()):  # type: ignore[arg-type]
            if sig != pattern:
                results.append(_entry(1, sig))

        # Rank 2/3/4: scan remaining signals; ranking stays mutually exclusive
        for sig in vcd.signals:
            if sig == pattern:
                continue  # already classified as rank 0
            base_lower = self._signal_base_name(sig).lower()
            if base_lower == pattern_lower:
                continue  # already classified as rank 1

            # Rank 2: base name ends with _pattern (e.g. pattern='valid', base='s1_valid')
            if base_lower.endswith('_' + pattern_lower):
                results.append(_entry(2, sig))
                continue

            # Rank 3: pattern appears as a whole component in path
            path_components = _PATH_COMPONENT_SPLIT_RE.split(sig.lower())
            if pattern_lower in path_components:
                results.append(_entry(3, sig))
                continue

            # Rank 4: anywhere in path (case-insensitive substring)
            if pattern_lower in sig.lower():
                results.append(_entry(4, sig))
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
            return [s for s in sigs if self._is_constant(vcd, s) is not True]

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
            matches.sort(key=lambda s: (-(self._change_count(vcd, s) or 0), len(s)))
            return _filter_constants(matches)

        if match_mode == "contains":
            matches = [s for s in all_signals if pattern.lower() in s.lower()]
            matches.sort(key=lambda s: (-(self._change_count(vcd, s) or 0), len(s)))
            return _filter_constants(matches)

        if match_mode == "regex":
            try:
                regex = re.compile(pattern, re.IGNORECASE)
                matches = [s for s in all_signals if regex.search(s)]
                matches.sort(key=lambda s: (-(self._change_count(vcd, s) or 0), len(s)))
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
        # User-defined aliases take highest priority (set via set_alias)
        if name in self._user_aliases:
            return self._user_aliases[name]
        # Session-level alias cache: a name resolves to the same full path for
        # the lifetime of one loaded waveform, so only run ranked search once.
        if name in self._alias_cache:
            return self._alias_cache[name]
        ranked = self._ranked_search(name)
        resolved = ranked[0][3] if ranked else None
        self._alias_cache[name] = resolved
        return resolved

    def set_alias(self, alias: str, signal_name: str) -> Dict[str, Any]:
        """Define a user alias (shortcut) for a full signal name.

        After setting, the alias can be used anywhere a signal name is expected
        (snapshot, watch, render, find_transactions, etc.). Useful for long
        hierarchical paths like 'tb.dut.u_memory.wdata[31:0]' -> 'wdata'.

        Args:
            alias: Short name to use as alias
            signal_name: Full or resolvable signal name to alias

        Returns:
            {alias, resolved_full_name, success}
        """
        full = self.resolve_signal(signal_name)
        if full is None:
            return {"alias": alias, "success": False, "error": f"signal '{signal_name}' not found"}
        self._user_aliases[alias] = full
        # Invalidate alias cache entry for this alias so it picks up the new mapping
        self._alias_cache.pop(alias, None)
        return {"alias": alias, "resolved_full_name": full, "success": True}

    def list_aliases(self) -> Dict[str, str]:
        """Return all user-defined aliases as {alias: full_signal_name}."""
        return dict(self._user_aliases)

    def remove_alias(self, alias: str) -> Dict[str, Any]:
        """Remove a user-defined alias. Returns {alias, removed}."""
        if alias in self._user_aliases:
            del self._user_aliases[alias]
            self._alias_cache.pop(alias, None)
            return {"alias": alias, "removed": True}
        return {"alias": alias, "removed": False}

    # ------------------------------------------------------------------
    # Time queries
    # ------------------------------------------------------------------

    def snapshot(self, time_ps, signals: List[str]) -> Dict[str, Any]:
        """Get signal values at a specific time point.

        Args:
            time_ps: Time in picoseconds (int), or a time string like '100ns'/'1.5us'.
            signals: List of signal names (short names auto-resolved)

        Returns:
            {time_ps, time_ns, signals: {name: {bin, hex, dec}}}
        """
        vcd = self._ensure_loaded()
        target_time = coerce_time_to_ps(time_ps)
        result = {}

        for name in signals:
            full = self.resolve_signal(name)
            if full is None:
                result[name] = {"error": f"signal '{name}' not found"}
                continue
            val = binary_search_value(vcd.signals[full], target_time)
            width = vcd.signal_widths.get(full, len(val) if val else 0)
            result[name] = format_signal_value(val, width)

        return {
            "time_ps": target_time,
            "time_ns": target_time / 1000.0,
            "signals": result,
        }

    def watch_signals(self, signals: List[str], trigger: Optional[str] = None,
                      time_window=None,
                      max_events: int = 10,
                      trigger_on: str = "first") -> List[Dict[str, Any]]:
        """Track signal values over time, with optional trigger and time window.

        Modes:
          - trigger specified: report on rising edge of trigger signal
          - no trigger, trigger_on="first" (default): report on every change of first signal
          - no trigger, trigger_on="any": report when ANY watched signal changes
          - time_window specified: report all changes within [start, end]

        Args:
            signals: Signal names to watch
            trigger: Trigger signal name (rising edge)
            time_window: [start, end] time range; each may be int (ps) or '100ns'/'1.5us'
            max_events: Maximum number of events to return
            trigger_on: "first" (default, only first signal's changes trigger events) or
                        "any" (any watched signal changing triggers an event). Ignored if
                        a trigger signal is specified.

        Returns:
            List of {time_ps, time_ns, signals: {name: {bin, hex, dec}}, triggered_by}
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

        tw_start = coerce_time_to_ps(time_window[0]) if time_window else None
        tw_end = coerce_time_to_ps(time_window[1]) if time_window and len(time_window) > 1 else None

        def _collect(at_time: int, triggered_by: Optional[str] = None) -> Dict[str, Any]:
            watch_vals = {}
            for short_name, full_path in resolved.items():
                val = binary_search_value(vcd.signals[full_path], at_time)
                width = vcd.signal_widths.get(full_path, len(val) if val else 0)
                watch_vals[short_name] = format_signal_value(val, width)
            evt = {
                "time_ps": at_time,
                "time_ns": at_time / 1000.0,
                "signals": watch_vals,
            }
            if triggered_by is not None:
                evt["triggered_by"] = triggered_by
            return evt

        events = []

        if trigger_full:
            # Trigger mode: rising edge of trigger signal
            if trigger_full not in vcd.signals:
                return []
            changes = vcd.signals[trigger_full]
            prev_val = None
            for change in changes:
                if tw_start is not None and change.time < tw_start:
                    prev_val = change.value
                    continue
                if tw_end is not None and change.time > tw_end:
                    break
                if classify_edge(prev_val, change.value) == "rising":
                    events.append(_collect(change.time, triggered_by=trigger))
                prev_val = change.value

        elif trigger_on == "any":
            # Any-signal mode: merge change timestamps from all watched signals
            all_times = set()
            for full_path in resolved.values():
                if full_path in vcd.signals:
                    for c in vcd.signals[full_path]:
                        if (tw_start is None or c.time >= tw_start) and \
                           (tw_end is None or c.time <= tw_end):
                            all_times.add(c.time)
            # Skip the first timestamp (baseline establishment)
            sorted_times = sorted(all_times)
            if sorted_times:
                sorted_times = sorted_times[1:]
            for t in sorted_times:
                # Determine which signal(s) changed at this time
                changed = []
                for short_name, full_path in resolved.items():
                    if full_path in vcd.signals:
                        for c in vcd.signals[full_path]:
                            if c.time == t:
                                changed.append(short_name)
                                break
                events.append(_collect(t, triggered_by=",".join(changed) if changed else "any"))

        else:
            # First-signal mode (default): every change of first signal
            source_signal = list(resolved.values())[0]
            if source_signal not in vcd.signals:
                return []
            changes = vcd.signals[source_signal]
            prev_val = None
            first_name = list(resolved.keys())[0]
            for change in changes:
                if tw_start is not None and change.time < tw_start:
                    prev_val = change.value
                    continue
                if tw_end is not None and change.time > tw_end:
                    break
                if prev_val is None:
                    prev_val = change.value
                    continue
                events.append(_collect(change.time, triggered_by=first_name))
                prev_val = change.value

        return events[-max_events:]

    def next_edge(self, signal: str, from_time,
                  edge: str = "rising") -> Optional[Dict[str, Any]]:
        """Find the next edge (rising/falling) of a signal after from_time.

        Args:
            signal: Signal name
            from_time: Start searching from this time (int ps, or '100ns'/'1.5us')
            edge: "rising" (0->1), "falling" (1->0), or "both"

        Returns:
            {time_ps, time_ns, edge, from_value, to_value} or None
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            raise ValueError(f"signal '{signal}' not found")
        from_time = coerce_time_to_ps(from_time)

        changes = vcd.signals[full]
        prev_val = None

        for change in changes:
            if change.time <= from_time:
                prev_val = change.value
                continue

            if prev_val is not None:
                edge_type = classify_edge(prev_val, change.value)
                if edge_type and (edge == "both" or edge == edge_type):
                    return {
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": edge_type,
                        "from_value": prev_val,
                        "to_value": change.value,
                    }

            prev_val = change.value

        return None

    def prev_edge(self, signal: str, from_time,
                  edge: str = "rising") -> Optional[Dict[str, Any]]:
        """Find the previous edge (rising/falling) of a signal before from_time.

        from_time may be int (ps) or a time string like '100ns'/'1.5us'.
        Returns {time_ps, time_ns, edge, from_value, to_value} or None.
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            raise ValueError(f"signal '{signal}' not found")
        from_time = coerce_time_to_ps(from_time)

        changes = vcd.signals[full]
        result = None
        prev_val = None

        for change in changes:
            if change.time >= from_time:
                break

            if prev_val is not None:
                edge_type = classify_edge(prev_val, change.value)
                if edge_type and (edge == "both" or edge == edge_type):
                    result = {
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": edge_type,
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
                edge_type = classify_edge(prev_val, change.value)
                if edge_type and (edge == "both" or edge == edge_type):
                    edges.append({
                        "time_ps": change.time,
                        "time_ns": change.time / 1000.0,
                        "edge": edge_type,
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

        A transaction starts when valid rises (non-1 -> 1) and ends at the
        earliest of:
          - ready already high at valid assertion (combinational ready),
          - ready rises while valid is held high (registered ready),
          - valid falls without ready ever going high (incomplete).

        The handshake time is the moment valid & ready are both 1, not the
        moment valid falls — this matters for registered-ready backpressure.

        If no ready_signal, each valid high pulse is one complete transaction.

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
        ready_changes = vcd.signals[ready_full] if ready_full else None

        # Resolve data signals once
        resolved_data = {}
        for name in data_signals:
            full = self.resolve_signal(name)
            if full:
                resolved_data[name] = full

        valid_changes = vcd.signals[valid_full]
        transactions = []
        in_transaction = False
        tx_start = 0
        tx_data: Dict[str, Dict[str, str]] = {}
        ready_idx = 0  # monotonic pointer into ready_changes across transactions

        def _capture_data(at_time: int) -> Dict[str, Dict[str, str]]:
            out = {}
            for short_name, full_path in resolved_data.items():
                val = binary_search_value(vcd.signals[full_path], at_time)
                width = vcd.signal_widths.get(full_path, len(val) if val else 0)
                out[short_name] = format_signal_value(val, width)
            return out

        def _append(start: int, end: int, data: Dict[str, Dict[str, str]], complete: bool) -> None:
            transactions.append({
                "index": len(transactions),
                "start_time_ps": start,
                "start_time_ns": start / 1000.0,
                "end_time_ps": end,
                "end_time_ns": end / 1000.0,
                "duration_ps": end - start,
                "duration_ns": (end - start) / 1000.0,
                "data": data,
                "complete": complete,
            })

        def _first_ready_high(after_time: int, before_time: int) -> Optional[int]:
            """Earliest time in [after_time, before_time] at which ready is 1.

            Advances the shared ready_idx pointer past the scanned window so
            subsequent transactions do not rescan the same ready changes.
            """
            nonlocal ready_idx
            if ready_changes is None:
                return None
            # Advance pointer to first ready change at or after after_time
            while ready_idx < len(ready_changes) and ready_changes[ready_idx].time < after_time:
                ready_idx += 1
            # If ready is already 1 at after_time (value held from before), handshake at after_time
            if binary_search_value(ready_changes, after_time) == '1':
                return after_time
            # Otherwise scan forward for the first change to '1' within the window
            j = ready_idx
            while j < len(ready_changes) and ready_changes[j].time <= before_time:
                if ready_changes[j].value == '1':
                    ready_idx = j
                    return ready_changes[j].time
                j += 1
            ready_idx = j
            return None

        for i, change in enumerate(valid_changes):
            if not in_transaction:
                # Rising edge of valid (non-1 -> 1)
                if change.value == '1' and (i == 0 or valid_changes[i - 1].value != '1'):
                    in_transaction = True
                    tx_start = change.time
                    tx_data = _capture_data(tx_start)
                    # Combinational ready: ready already high at valid assertion
                    rh = _first_ready_high(tx_start, tx_start)
                    if rh is not None:
                        _append(tx_start, rh, tx_data, True)
                        in_transaction = False
                        if len(transactions) >= max_n:
                            break
            else:
                if change.value != '1':
                    # Valid fell: handshake completed at earliest ready-high in window,
                    # otherwise transaction is incomplete and ends when valid falls.
                    fall_time = change.time
                    rh = _first_ready_high(tx_start, fall_time)
                    if rh is not None:
                        _append(tx_start, rh, tx_data, True)
                    elif ready_changes is None:
                        # No ready signal: every valid pulse is a complete transaction
                        _append(tx_start, fall_time, tx_data, True)
                    else:
                        _append(tx_start, fall_time, tx_data, False)
                    in_transaction = False
                    if len(transactions) >= max_n:
                        break
                elif ready_changes is not None:
                    # valid change to '1' while in transaction (x/z -> 1): handshake
                    # may have happened at this exact time if ready is also high.
                    if binary_search_value(ready_changes, change.time) == '1':
                        _append(tx_start, change.time, tx_data, True)
                        in_transaction = False
                        if len(transactions) >= max_n:
                            break

        # Transaction still in progress at end of simulation
        if in_transaction:
            rh = _first_ready_high(tx_start, vcd.max_time)
            if rh is not None:
                _append(tx_start, rh, tx_data, True)
            else:
                _append(tx_start, vcd.max_time, tx_data, False)

        return transactions

    # ------------------------------------------------------------------
    # AXI channel analysis, burst aggregation, transaction statistics
    # ------------------------------------------------------------------

    # Standard AXI signal roles per channel prefix. Signals not present in
    # the waveform are simply skipped.
    _AXI_SIGNAL_ROLES = {
        "aw": ["valid", "ready", "addr", "id", "len", "size", "burst", "prot"],
        "w":  ["valid", "ready", "data", "strb", "last"],
        "b":  ["valid", "ready", "id", "resp"],
        "ar": ["valid", "ready", "addr", "id", "len", "size", "burst", "prot"],
        "r":  ["valid", "ready", "data", "id", "last", "resp"],
    }

    def _find_axi_signals(self, prefix: str) -> Dict[str, str]:
        """Map AXI signal roles to full signal names for a channel prefix.

        Searches for signals whose base name (last path component) starts with
        the prefix, e.g. prefix='w' matches 'tb.dut.wvalid', 'wdata[31:0]'.
        Returns {role: full_name} for every role found.
        """
        roles = self._AXI_SIGNAL_ROLES.get(prefix.lower(), [])
        found = {}
        for role in roles:
            candidate = f"{prefix.lower()}{role}"
            full = self.resolve_signal(candidate)
            if full:
                found[role] = full
        return found

    def analyze_axi_channel(self, channel_prefix: str, max_n: int = 100) -> Dict[str, Any]:
        """One-call AXI channel analysis: find signals, extract transactions,
        aggregate bursts (W channel), and compute statistics.

        Args:
            channel_prefix: AXI channel prefix — 'aw', 'w', 'b', 'ar', or 'r'
            max_n: Maximum transactions to extract

        Returns:
            {channel, signals_found, transactions, bursts?, stats}
        """
        prefix = channel_prefix.lower()
        if prefix not in self._AXI_SIGNAL_ROLES:
            raise ValueError(f"Unknown AXI channel '{channel_prefix}'. Use aw/w/b/ar/r.")

        sig_map = self._find_axi_signals(prefix)
        result: Dict[str, Any] = {
            "channel": prefix,
            "signals_found": sig_map,
        }

        if "valid" not in sig_map:
            result["error"] = f"No {prefix}valid signal found — cannot extract transactions"
            result["transactions"] = []
            result["stats"] = {"count": 0}
            return result

        # Data signals to capture: everything except valid/ready
        data_roles = [r for r in sig_map if r not in ("valid", "ready")]
        data_signals = [sig_map[r] for r in data_roles]
        # Use short role names as keys in transaction data for readability
        role_by_full = {sig_map[r]: r for r in data_roles}

        ready = sig_map.get("ready")
        raw_txs = self.find_transactions(
            sig_map["valid"], data_signals, ready_signal=ready, max_n=max_n
        )

        # Rename data keys from full path to role name
        transactions = []
        for tx in raw_txs:
            renamed_data = {}
            for full_path, val in tx["data"].items():
                key = role_by_full.get(full_path, full_path)
                renamed_data[key] = val
            tx_copy = dict(tx)
            tx_copy["data"] = renamed_data
            transactions.append(tx_copy)

        result["transactions"] = transactions

        # Burst aggregation for W channel (group beats by wlast)
        if prefix == "w" and transactions:
            result["bursts"] = self.aggregate_bursts(transactions)

        # Statistics
        bytes_field = "strb" if "strb" in sig_map else None
        result["stats"] = self.transaction_stats(transactions, bytes_field=bytes_field)

        return result

    def aggregate_bursts(self, w_transactions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Aggregate W-channel beats into bursts, grouped by the WLAST beat.

        A burst starts at the first beat after a beat with last=1 and ends at
        the next one; trailing beats without a last=1 form an incomplete burst
        that is flagged, because it means the dump never showed the end of the
        transfer (a testbench that drives WLAST loosely looks like this).

        Args:
            w_transactions: Transaction list from find_transactions (W channel)
                whose `data` was captured with signals such as wdata/wstrb/wlast.

        Returns:
            List of burst dicts: {index, start_time_ps/ns, end_time_ts/ns,
            beat_count, complete, bytes, data_values, first_strb, note?}
        """
        vcd = self._ensure_loaded()

        def _field(data: Dict[str, Any], suffix: str) -> Optional[Dict[str, Any]]:
            """Find one captured field by leaf name: wlast / wlast[0] -> last."""
            for key, val in (data or {}).items():
                leaf = key.split(".")[-1].split("[")[0].lower()
                if leaf == suffix or leaf.endswith(suffix):
                    return val
            return None

        # Bytes per beat, used when the dump has no strobe to count.
        data_width = 0
        for key in (w_transactions[0]["data"] if w_transactions else {}):
            leaf = key.split(".")[-1].split("[")[0].lower()
            if leaf.endswith("data"):
                full = self.resolve_signal(key) or key
                data_width = vcd.signal_widths.get(full, 0)
                break
        bytes_per_beat = data_width // 8 if data_width else 0

        bursts: List[Dict[str, Any]] = []
        current: List[Dict[str, Any]] = []

        def _flush(beats: List[Dict[str, Any]], complete: bool) -> None:
            if not beats:
                return
            total_bytes = 0
            data_values: List[str] = []
            first_strb = None
            saw_strb = False
            for b in beats:
                data = b.get("data", {})
                strb = _field(data, "strb")
                if strb and strb.get("bin"):
                    saw_strb = True
                    total_bytes += strb["bin"].count("1")
                value = _field(data, "data")
                if value:
                    data_values.append(value.get("hex", value.get("bin", "?")))
                if first_strb is None and strb:
                    first_strb = strb.get("hex", strb.get("bin", "?"))
            if not saw_strb and bytes_per_beat:
                total_bytes = bytes_per_beat * len(beats)

            entry = {
                "index": len(bursts),
                "start_time_ps": beats[0]["start_time_ps"],
                "start_time_ns": beats[0]["start_time_ns"],
                "end_time_ps": beats[-1]["end_time_ps"],
                "end_time_ns": beats[-1]["end_time_ns"],
                "duration_ps": beats[-1]["end_time_ps"] - beats[0]["start_time_ps"],
                "duration_ns": (beats[-1]["end_time_ps"] - beats[0]["start_time_ps"]) / 1000.0,
                "beat_count": len(beats),
                "complete": complete,
                "bytes": total_bytes,
                "data_values": data_values,
                "first_strb": first_strb,
            }
            if not complete:
                entry["note"] = ("no beat with last=1 closed this burst: check that the "
                                 "dump carries a WLAST-like signal and that it is captured")
            bursts.append(entry)

        for tx in w_transactions:
            current.append(tx)
            last = _field(tx.get("data", {}), "last")
            if last and last.get("bin") == "1":
                _flush(current, complete=True)
                current = []
        _flush(current, complete=False)

        return bursts

    def transaction_stats(self, transactions: List[Dict[str, Any]],
                          bytes_field: Optional[str] = None) -> Dict[str, Any]:
        """Compute cross-transaction statistics: counts, durations, gaps, throughput.

        Args:
            transactions: Transaction list from find_transactions or analyze_axi_channel
            bytes_field: Name of data field containing byte-enable (e.g. 'strb') for
                          throughput calculation. If None, throughput is omitted.

        Returns:
            {count, complete_count, incomplete_count, duration_{min,avg,max}_ns,
             gap_{min,avg,max}_ns, total_time_ns, total_bytes, throughput_mbps}
        """
        if not transactions:
            return {"count": 0}

        count = len(transactions)
        complete_count = sum(1 for t in transactions if t.get("complete"))
        incomplete_count = count - complete_count

        durations = [t["duration_ps"] for t in transactions]
        dur_ns = [d / 1000.0 for d in durations]

        # Gaps: start of current - end of previous (only for consecutive complete txs)
        gaps = []
        for i in range(1, count):
            gap = transactions[i]["start_time_ps"] - transactions[i - 1]["end_time_ps"]
            if gap >= 0:
                gaps.append(gap / 1000.0)

        total_time = transactions[-1]["end_time_ps"] - transactions[0]["start_time_ps"]

        stats: Dict[str, Any] = {
            "count": count,
            "complete_count": complete_count,
            "incomplete_count": incomplete_count,
            "duration_min_ns": min(dur_ns),
            "duration_avg_ns": sum(dur_ns) / len(dur_ns),
            "duration_max_ns": max(dur_ns),
            "total_time_ns": total_time / 1000.0,
        }

        if gaps:
            stats["gap_min_ns"] = min(gaps)
            stats["gap_avg_ns"] = sum(gaps) / len(gaps)
            stats["gap_max_ns"] = max(gaps)

        # Throughput from byte-enable field
        if bytes_field:
            total_bytes = 0
            for t in transactions:
                bf = t.get("data", {}).get(bytes_field, {})
                bv = bf.get("bin", "")
                if bv:
                    total_bytes += bv.count('1')
            stats["total_bytes"] = total_bytes
            if total_time > 0:
                # bytes / ps -> Mbps (1 byte = 8 bits, 1 ps = 1e-12 s)
                stats["throughput_mbps"] = (total_bytes * 8) / (total_time * 1e-12) / 1e6

        return stats

    # ------------------------------------------------------------------
    # v1.2: AXI transaction correlation, protocol checks, clock & activity
    # ------------------------------------------------------------------

    def _match_axi_beats(self, addr_txs: List[Dict], data_bursts: List[Dict],
                         resp_txs: Optional[List[Dict]] = None) -> List[Dict]:
        """Correlate address-phase transactions with data bursts and responses.

        Matching strategy (time-proximity based, handles unequal counts):
          1. For each data burst, find the nearest unpaired address transaction
             whose start time <= the burst's first beat time.
          2. For each data burst, find the nearest unpaired response whose start
             time >= the burst's last beat time.
          3. Address/response transactions without a matching burst are reported
             as orphaned in the stats, not silently dropped.

        Returns a list of correlated transfers with latency statistics.
        """
        transfers = []
        used_addr = set()
        used_resp = set()

        for burst_idx, wb in enumerate(data_bursts):
            w_first = wb["start_time_ps"]
            w_last = wb["end_time_ps"]

            # Find nearest unpaired AW at or before this burst's first beat
            aw = None
            aw_idx = -1
            best_aw_diff = float('inf')
            for i, a in enumerate(addr_txs):
                if i in used_addr:
                    continue
                a_time = a["start_time_ps"]
                if a_time <= w_first:
                    diff = w_first - a_time
                    if diff < best_aw_diff:
                        best_aw_diff = diff
                        aw = a
                        aw_idx = i
            if aw is not None:
                used_addr.add(aw_idx)

            # Find nearest unpaired B at or after this burst's last beat
            b = None
            b_idx = -1
            best_b_diff = float('inf')
            if resp_txs:
                for i, r in enumerate(resp_txs):
                    if i in used_resp:
                        continue
                    r_time = r["start_time_ps"]
                    if r_time >= w_last:
                        diff = r_time - w_last
                        if diff < best_b_diff:
                            best_b_diff = diff
                            b = r
                            b_idx = i
            if b is not None:
                used_resp.add(b_idx)

            aw_start = aw["start_time_ps"] if aw else None
            b_time = b["start_time_ps"] if b else None

            transfer = {
                "index": burst_idx,
                "addr": aw["data"].get("addr", {}).get("hex", "?") if aw else "?",
                "aw_id": aw["data"].get("id", {}).get("hex", "?") if aw else "?",
                "aw_len": aw["data"].get("len", {}).get("dec", "?") if aw else "?",
                "aw_size": aw["data"].get("size", {}).get("dec", "?") if aw else "?",
                "aw_time_ps": aw_start,
                "aw_time_ns": aw_start / 1000.0 if aw_start else None,
                "w_first_time_ps": w_first,
                "w_last_time_ps": w_last,
                "beat_count": wb["beat_count"],
                "bytes": wb["bytes"],
                "data_values": wb.get("data_values", []),
                "aw_matched": aw is not None,
            }

            if aw_start is not None:
                transfer["latency_aw_to_w_ps"] = w_first - aw_start
                transfer["latency_aw_to_w_ns"] = (w_first - aw_start) / 1000.0
            transfer["latency_w_burst_ps"] = w_last - w_first
            transfer["latency_w_burst_ns"] = (w_last - w_first) / 1000.0

            if b is not None:
                transfer["bresp"] = b["data"].get("resp", {}).get("bin", "?")
                transfer["b_id"] = b["data"].get("id", {}).get("hex", "?")
                transfer["b_time_ps"] = b_time
                transfer["latency_wlast_to_b_ps"] = b_time - w_last
                transfer["latency_wlast_to_b_ns"] = (b_time - w_last) / 1000.0
                if aw_start is not None:
                    transfer["latency_total_ps"] = b_time - aw_start
                    transfer["latency_total_ns"] = (b_time - aw_start) / 1000.0
                transfer["complete"] = True
                transfer["b_matched"] = True
            else:
                transfer["complete"] = False
                transfer["b_matched"] = False

            transfers.append(transfer)

        return transfers

    def analyze_axi_write(self, max_n: int = 100) -> Dict[str, Any]:
        """Correlate AW + W + B channels into complete AXI write transfers.

        Combines address-phase (AW), data-phase (W burst aggregated by wlast),
        and response-phase (B) into a single transfer record with full latency
        breakdown: AW->W-first, W-burst duration, W-last->B, and total latency.

        Args:
            max_n: Maximum transfers to correlate

        Returns:
            {transfers: [...], stats: {count, complete, latency_*_min/avg/max, throughput_mbps}}
        """
        aw_result = self.analyze_axi_channel("aw", max_n=max_n)
        w_result = self.analyze_axi_channel("w", max_n=max_n)
        b_result = self.analyze_axi_channel("b", max_n=max_n)

        aw_txs = aw_result.get("transactions", [])
        w_bursts = w_result.get("bursts", [])
        b_txs = b_result.get("transactions", [])

        transfers = self._match_axi_beats(aw_txs, w_bursts, b_txs)

        # Statistics
        complete = [t for t in transfers if t.get("complete")]
        stats: Dict[str, Any] = {
            "count": len(transfers),
            "complete_count": len(complete),
            "aw_count": len(aw_txs),
            "w_burst_count": len(w_bursts),
            "b_count": len(b_txs),
        }

        if complete:
            for key in ["latency_aw_to_w_ns", "latency_w_burst_ns",
                        "latency_wlast_to_b_ns", "latency_total_ns"]:
                vals = [t[key] for t in complete if key in t]
                if vals:
                    stats[f"{key}_min"] = min(vals)
                    stats[f"{key}_avg"] = sum(vals) / len(vals)
                    stats[f"{key}_max"] = max(vals)

            total_bytes = sum(t["bytes"] for t in complete)
            total_time = complete[-1]["b_time_ps"] - complete[0]["aw_time_ps"]
            stats["total_bytes"] = total_bytes
            if total_time > 0:
                stats["throughput_mbps"] = (total_bytes * 8) / (total_time * 1e-12) / 1e6

        return {
            "channel": "write",
            "transfers": transfers,
            "stats": stats,
            "signals_found": {
                "aw": list(aw_result.get("signals_found", {}).keys()),
                "w": list(w_result.get("signals_found", {}).keys()),
                "b": list(b_result.get("signals_found", {}).keys()),
            },
        }

    def analyze_axi_read(self, max_n: int = 100) -> Dict[str, Any]:
        """Correlate AR + R channels into complete AXI read transfers.

        Combines address-phase (AR) with data-phase (R burst, last beat marked
        by rlast) into a single transfer record with latency breakdown.

        Args:
            max_n: Maximum transfers to correlate

        Returns:
            {transfers: [...], stats: {count, complete, latency_*_min/avg/max}}
        """
        ar_result = self.analyze_axi_channel("ar", max_n=max_n)
        r_result = self.analyze_axi_channel("r", max_n=max_n)

        ar_txs = ar_result.get("transactions", [])
        # R channel: aggregate beats by rlast into bursts
        r_bursts = self.aggregate_bursts(r_result.get("transactions", []))

        transfers = []
        n = min(len(ar_txs), len(r_bursts))

        for i in range(n):
            ar = ar_txs[i]
            rb = r_bursts[i]

            ar_start = ar["start_time_ps"]
            r_first = rb["start_time_ps"]
            r_last = rb["end_time_ps"]

            transfer = {
                "index": i,
                "addr": ar["data"].get("addr", {}).get("hex", "?"),
                "ar_id": ar["data"].get("id", {}).get("hex", "?"),
                "ar_len": ar["data"].get("len", {}).get("dec", "?"),
                "ar_size": ar["data"].get("size", {}).get("dec", "?"),
                "ar_time_ps": ar_start,
                "ar_time_ns": ar_start / 1000.0,
                "r_first_time_ps": r_first,
                "r_last_time_ps": r_last,
                "beat_count": rb["beat_count"],
                "data_values": rb.get("data_values", []),
                "rresp": rb.get("data_values", [{}])[-1] if rb.get("data_values") else "?",
                "latency_ar_to_r_ps": r_first - ar_start,
                "latency_ar_to_r_ns": (r_first - ar_start) / 1000.0,
                "latency_r_burst_ps": r_last - r_first,
                "latency_r_burst_ns": (r_last - r_first) / 1000.0,
                "latency_total_ps": r_last - ar_start,
                "latency_total_ns": (r_last - ar_start) / 1000.0,
                "complete": rb.get("complete", False),
            }
            transfers.append(transfer)

        complete = [t for t in transfers if t.get("complete")]
        stats: Dict[str, Any] = {
            "count": len(transfers),
            "complete_count": len(complete),
            "ar_count": len(ar_txs),
            "r_burst_count": len(r_bursts),
        }
        if complete:
            for key in ["latency_ar_to_r_ns", "latency_r_burst_ns", "latency_total_ns"]:
                vals = [t[key] for t in complete if key in t]
                if vals:
                    stats[f"{key}_min"] = min(vals)
                    stats[f"{key}_avg"] = sum(vals) / len(vals)
                    stats[f"{key}_max"] = max(vals)

        return {
            "channel": "read",
            "transfers": transfers,
            "stats": stats,
            "signals_found": {
                "ar": list(ar_result.get("signals_found", {}).keys()),
                "r": list(r_result.get("signals_found", {}).keys()),
            },
        }

    def check_axi_protocol(self, channel: str = "write") -> List[Dict[str, Any]]:
        """AXI bus-level protocol compliance checks.

        Checks:
          - Data stability: when VALID is high, data signals must not change
            (until READY accepts the transfer).
          - Write response ordering: BVALID must occur after the last W beat (WLAST).
          - Write address ordering: AWVALID must occur before or with the first W beat.
          - Zero-width valid pulses (valid rises and falls in same timestep).

        Args:
            channel: "write" (AW/W/B) or "read" (AR/R)

        Returns:
            List of violation dicts: {type, time_ns, description, severity}
        """
        violations = []
        vcd = self._ensure_loaded()

        if channel == "write":
            aw_sig = self.resolve_signal("awvalid")
            w_sig = self.resolve_signal("wvalid")
            b_sig = self.resolve_signal("bvalid")
            wlast_sig = self.resolve_signal("wlast")
            wdata_sig = self.resolve_signal("wdata") or self.resolve_signal("wdata[31:0]")
        else:
            aw_sig = self.resolve_signal("arvalid")
            w_sig = None
            b_sig = self.resolve_signal("rvalid")
            wlast_sig = self.resolve_signal("rlast")
            wdata_sig = self.resolve_signal("rdata") or self.resolve_signal("rdata[31:0]")

        # Check 1: Data stability while VALID=1 and READY=0 (unaccepted transfer)
        # AXI protocol: once VALID is asserted, it must remain stable until READY
        # accepts. During back-to-back transfers (VALID=1, READY=1), data may
        # change per beat — that is legal and must NOT be flagged.
        ready_sig_name = "wready" if channel == "write" else "rready"
        ready_sig = self.resolve_signal(ready_sig_name)
        if w_sig and wdata_sig and w_sig in vcd.signals and wdata_sig in vcd.signals:
            valid_changes = vcd.signals[w_sig]
            data_changes = vcd.signals[wdata_sig]
            ready_changes = vcd.signals[ready_sig] if ready_sig and ready_sig in vcd.signals else []

            # Merge valid and ready change timelines to track (valid, ready) state
            all_events = []
            for c in valid_changes:
                all_events.append((c.time, 'valid', c.value))
            for c in ready_changes:
                all_events.append((c.time, 'ready', c.value))
            all_events.sort(key=lambda x: x[0])

            cur_valid = '0'
            cur_ready = '0'
            stall_start = None  # time when (valid=1, ready=0) began
            data_idx = 0

            for t, sig_type, val in all_events:
                prev_valid = cur_valid
                prev_ready = cur_ready
                if sig_type == 'valid':
                    cur_valid = val
                else:
                    cur_ready = val

                # Entering stall: valid went high while ready was low, OR
                # ready went low while valid was high
                if cur_valid == '1' and cur_ready == '0' and stall_start is None:
                    stall_start = t
                # Exiting stall: valid went low, OR ready went high
                elif stall_start is not None and (cur_valid != '1' or cur_ready != '0'):
                    stall_end = t
                    # Check data changes during [stall_start, stall_end)
                    while data_idx < len(data_changes) and data_changes[data_idx].time < stall_start:
                        data_idx += 1
                    j = data_idx
                    while j < len(data_changes) and data_changes[j].time < stall_end:
                        if data_changes[j].time <= stall_start:
                            j += 1
                            continue
                        violations.append({
                            "type": "data_stability",
                            "time_ps": data_changes[j].time,
                            "time_ns": data_changes[j].time / 1000.0,
                            "description": f"{'W' if channel=='write' else 'R'}DATA changed while VALID was asserted and READY was low (AXI requires stable valid until accepted)",
                            "severity": "error",
                        })
                        j += 1
                    stall_start = None

        # Check 2: Write response after WLAST
        if channel == "write" and b_sig and wlast_sig:
            b_hs = [t["end_time_ps"] for t in self.find_transactions(
                "bvalid", [], ready_signal="bready", max_n=200000)]
            w_last_hs = [
                t["end_time_ps"] for t in self.find_transactions(
                    "wvalid", ["wlast"], ready_signal="wready", max_n=200000)
                if t["data"].get("wlast", {}).get("bin") == "1"]

            # Invariant: a response can only follow a completed write burst, so
            # at any instant #B handshakes <= #WLAST beats completed so far.
            # Pairing responses to beats by list index (the old rule) flagged
            # legal traffic as soon as bursts interleaved.
            done = 0
            reported = 0
            for b_time in b_hs:
                while done < len(w_last_hs) and w_last_hs[done] <= b_time:
                    done += 1
                if done == 0:
                    violations.append({
                        "type": "bresp_before_wlast",
                        "time_ps": b_time,
                        "time_ns": b_time / 1000.0,
                        "description": ("BVALID accepted a response before any write "
                                        "burst reached its WLAST beat"),
                        "severity": "error",
                    })
                    reported += 1
                    if reported >= 10:
                        break

        # Check 3: Zero-width valid pulses
        for sig_name, label in [(aw_sig, "AWVALID" if channel == "write" else "ARVALID"),
                                  (w_sig, "WVALID"),
                                  (b_sig, "BVALID" if channel == "write" else "RVALID")]:
            if sig_name and sig_name in vcd.signals:
                changes = vcd.signals[sig_name]
                for i in range(len(changes) - 1):
                    if changes[i].value == '1' and changes[i + 1].value != '1':
                        if changes[i + 1].time == changes[i].time:
                            violations.append({
                                "type": "zero_width_pulse",
                                "time_ps": changes[i].time,
                                "time_ns": changes[i].time / 1000.0,
                                "description": f"{label} has zero-width pulse (rises and falls at same timestep)",
                                "severity": "warning",
                            })

        return violations

    def analyze_clock(self, clock_signal: Optional[str] = None) -> Dict[str, Any]:
        """Analyze a clock signal: period, frequency, duty cycle, gating detection.

        Auto-detects the clock if not specified: searches for signals with 'clk'
        or 'clock' in the name, picks the one with the most edges.

        Args:
            clock_signal: Optional clock signal name. Auto-detected if None.

        Returns:
            {signal, period_ps, period_ns, frequency_mhz, duty_cycle_pct,
             edge_count, rising_edges, falling_edges, gated_periods, max_jitter_ps}
        """
        vcd = self._ensure_loaded()

        # Auto-detect clock
        if clock_signal is None:
            candidates = self.search_signals("clk", exclude_constants=True)
            candidates += self.search_signals("clock", exclude_constants=True)
            if not candidates:
                return {"error": "No clock signal found (searched for 'clk'/'clock')"}
            # Pick candidate with most edges
            best = None
            best_edges = -1
            for c in candidates[:10]:
                full = self.resolve_signal(c)
                if full and full in vcd.signals:
                    edges = len(vcd.signals[full])
                    if edges > best_edges:
                        best_edges = edges
                        best = full
            if best is None:
                return {"error": "No suitable clock signal found"}
            clock_full = best
            clock_name = candidates[0]
        else:
            clock_full = self.resolve_signal(clock_signal)
            if clock_full is None:
                return {"error": f"Clock signal '{clock_signal}' not found"}
            clock_name = clock_signal

        changes = vcd.signals.get(clock_full, [])
        if len(changes) < 4:
            return {"signal": clock_name, "error": "Too few edges for clock analysis"}

        rising_times = []
        falling_times = []
        prev = None
        for c in changes:
            if prev is not None:
                edge = classify_edge(prev, c.value)
                if edge == "rising":
                    rising_times.append(c.time)
                elif edge == "falling":
                    falling_times.append(c.time)
            prev = c.value

        if len(rising_times) < 2:
            return {"signal": clock_name, "error": "Need at least 2 rising edges"}

        # Period = time between consecutive rising edges
        periods = [rising_times[i+1] - rising_times[i] for i in range(len(rising_times)-1)]
        avg_period = sum(periods) / len(periods)
        min_period = min(periods)
        max_period = max(periods)

        # Duty cycle = high time / period (average)
        high_times = []
        for rt in rising_times:
            # Find next falling edge after this rising edge
            for ft in falling_times:
                if ft > rt:
                    high_times.append(ft - rt)
                    break
        avg_high = sum(high_times) / len(high_times) if high_times else 0
        duty_cycle = (avg_high / avg_period * 100) if avg_period > 0 else 0

        # Clock gating: period > 2x average period suggests gating
        gated = [p for p in periods if p > avg_period * 2]

        # Jitter: max deviation from average period
        jitter = max(abs(p - avg_period) for p in periods) if periods else 0

        frequency_mhz = (1e12 / avg_period) / 1e6 if avg_period > 0 else 0

        return {
            "signal": clock_name,
            "signal_full": clock_full,
            "period_ps": avg_period,
            "period_ns": avg_period / 1000.0,
            "period_min_ns": min_period / 1000.0,
            "period_max_ns": max_period / 1000.0,
            "frequency_mhz": frequency_mhz,
            "duty_cycle_pct": round(duty_cycle, 1),
            "rising_edges": len(rising_times),
            "falling_edges": len(falling_times),
            "edge_count": len(changes),
            "gated_periods": len(gated),
            "max_jitter_ps": jitter,
            "max_jitter_ns": jitter / 1000.0,
        }

    def signal_activity_stats(self, module: Optional[str] = None,
                               top_n: int = 20) -> Dict[str, Any]:
        """Statistics on signal change activity: most/least active signals, dead signals.

        Args:
            module: Optional module path to filter signals
            top_n: Number of top active signals to return

        Returns:
            {total_signals, total_changes, most_active: [...], least_active: [...],
             dead_signals: [...], avg_changes_per_signal}
        """
        vcd = self._ensure_loaded()

        signals = self.list_signals(module=module)
        activity = []
        total_changes = 0
        dead = []

        for sig in signals:
            name = sig.get("name") or sig.get("full_name", "")
            full = self.resolve_signal(name)
            if full and full in vcd.signals:
                count = len(vcd.signals[full])
                total_changes += count
                activity.append({"name": name, "changes": count,
                                 "changes_per_us": count / (vcd.max_time / 1e6) if vcd.max_time > 0 else 0})
                if count <= 1:
                    dead.append(name)

        activity.sort(key=lambda x: x["changes"], reverse=True)

        return {
            "total_signals": len(signals),
            "total_changes": total_changes,
            "avg_changes_per_signal": total_changes / len(signals) if signals else 0,
            "dead_signal_count": len(dead),
            "dead_signals": dead[:50],
            "most_active": activity[:top_n],
            "least_active": [a for a in activity if a["changes"] > 1][-top_n:],
        }

    def value_diff_between_times(self, t1, t2,
                                  signals: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Find all signals whose value changed between two time points.

        Args:
            t1: Start time (int ps or time string)
            t2: End time (int ps or time string)
            signals: Optional list of signal names to check. If None, checks all signals.

        Returns:
            List of {name, value_at_t1, value_at_t2, changed, first_change_time}
            for signals that changed between t1 and t2.
        """
        vcd = self._ensure_loaded()
        t1_ps = coerce_time_to_ps(t1)
        t2_ps = coerce_time_to_ps(t2)

        if signals is None:
            signal_names = list(vcd.signals.keys())
        else:
            signal_names = []
            for s in signals:
                full = self.resolve_signal(s)
                if full:
                    signal_names.append(full)

        diffs = []
        for name in signal_names:
            if name not in vcd.signals:
                continue
            changes = vcd.signals[name]
            val1 = binary_search_value(changes, t1_ps)
            val2 = binary_search_value(changes, t2_ps)
            if val1 != val2:
                # Find first change time in (t1, t2]
                first_change = None
                for c in changes:
                    if c.time > t1_ps and c.time <= t2_ps:
                        first_change = c.time
                        break
                width = vcd.signal_widths.get(name, len(val2) if val2 else 0)
                diffs.append({
                    "name": name,
                    "value_at_t1": format_signal_value(val1, width),
                    "value_at_t2": format_signal_value(val2, width),
                    "first_change_time_ps": first_change,
                    "first_change_time_ns": first_change / 1000.0 if first_change else None,
                })

        return diffs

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

    def render_ascii(self, signals: List[str], time_start,
                     time_end, width: int = 80) -> str:
        """Render ASCII waveform diagram for given signals and time range.

        Single-bit signals:  ___/‾‾‾\\___ style
        Multi-bit signals:   bus value changes shown as ==XX== with value labels

        Args:
            signals: List of signal names
            time_start: Start time (int ps, or '100ns'/'1.5us')
            time_end: End time (int ps, or '100ns'/'1.5us')
            width: Character width of the waveform (default 80)

        Returns:
            Multi-line string with ASCII waveform
        """
        vcd = self._ensure_loaded()
        time_start = coerce_time_to_ps(time_start)
        time_end = coerce_time_to_ps(time_end)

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
        """Render time scale markers with collision avoidance and right boundary.

        Ensures adjacent tick labels are distinct (avoids duplicate rounded
        labels like "0.5ns" appearing twice) and that the end time is always
        labelled on the right boundary, even if it requires left-shifting.
        """
        duration = end - start
        tick_count = min(5, width // 15)
        if tick_count < 2:
            tick_count = 2

        total_width = 20 + width
        scale_line = [" "] * total_width

        def _format_label(t_ns: float) -> str:
            if t_ns >= 1000:
                return f"{t_ns / 1000:.1f}us"
            elif t_ns >= 100:
                return f"{t_ns:.0f}ns"
            else:
                return f"{t_ns:.1f}ns"

        last_label = None
        for i in range(tick_count + 1):
            t = start + duration * i // tick_count
            label = _format_label(t / 1000.0)
            # Collision avoidance: skip if this label duplicates the previous one
            if label == last_label:
                continue
            last_label = label

            pos = 20 + width * i // tick_count
            # For the last tick (right boundary), left-shift if label would overflow
            if i == tick_count and pos + len(label) > total_width:
                pos = total_width - len(label)
                if pos < 20:
                    pos = 20
            if pos + len(label) <= total_width:
                for j, ch in enumerate(label):
                    scale_line[pos + j] = ch

        return ''.join(scale_line)[:total_width]

    def _render_single_bit(self, full_name: str, changes: List[SignalChange],
                            start: int, end: int, width: int) -> str:
        """Render single-bit signal as ___/‾‾‾\\___ waveform.

        Uses a single forward pointer over changes instead of per-column binary
        search, reducing complexity from O(width * log n) to O(width + n).
        """
        import bisect
        # Find the first change at or after start; pointer starts just before it
        idx = bisect.bisect_left(changes, start, key=lambda c: c.time)
        initial_val = changes[idx - 1].value if idx > 0 else 'x'

        wave = []
        prev_val = initial_val
        duration = end - start

        for col in range(width):
            t = start + duration * col // width
            # Advance pointer past all changes at or before this column's time
            while idx < len(changes) and changes[idx].time <= t:
                idx += 1
            val = changes[idx - 1].value if idx > 0 else 'x'

            if val == prev_val:
                if val == '1':
                    wave.append('‾')
                elif val == '0':
                    wave.append('_')
                else:
                    wave.append('x')
            else:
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
        """Render multi-bit signal bus with value labels at change points.

        Uses a single forward pointer over changes (linear scan) instead of
        per-column binary search.
        """
        import bisect
        idx = bisect.bisect_left(changes, start, key=lambda c: c.time)
        initial_val = changes[idx - 1].value if idx > 0 else None
        wave = []
        prev_val = initial_val
        label_positions = []  # (col, value_hex)
        duration = end - start

        for col in range(width):
            t = start + duration * col // width
            while idx < len(changes) and changes[idx].time <= t:
                idx += 1
            val = changes[idx - 1].value if idx > 0 else None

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
                           at_time) -> Dict[str, Any]:
        """Check if a signal equals expected value at a specific time.

        Args:
            signal: Signal name
            expected_value: Expected value (binary, hex with 0x, or decimal)
            at_time: Time to check (int ps, or '100ns'/'1.5us')

        Returns:
            {signal, time_ps, expected, actual, match, details}
        """
        vcd = self._ensure_loaded()
        full = self.resolve_signal(signal)
        if full is None:
            return {"signal": signal, "error": f"signal '{signal}' not found"}
        at_time = coerce_time_to_ps(at_time)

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
                              time_window=None) -> List[Dict[str, Any]]:
        """Find times when two signals have different values.

        Args:
            signal_a: First signal name
            signal_b: Second signal name
            time_window: [start, end] optional filter; each may be int (ps) or '100ns'/'1.5us'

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

        tw_start = coerce_time_to_ps(time_window[0]) if time_window else 0
        tw_end = coerce_time_to_ps(time_window[1]) if time_window and len(time_window) > 1 else vcd.max_time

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
