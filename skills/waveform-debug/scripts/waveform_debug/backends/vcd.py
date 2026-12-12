#!/usr/bin/env python3
"""
VCD backend: pure-stdlib streaming parser, plus the fsdb2vcd escape hatch.

This is the fallback reader for machines without Verdi (Windows dev boxes,
CI). It has no third-party dependency at all — that property is the reason
it stays in the tree even though an NPI backend reads FSDB far faster.
"""

import os
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

from ..store import SignalChanges
from ..core import (
    ParsedVCD,
    SignalChange,
    _REAL_CHANGE_RE,
    _VECTOR_CHANGE_RE,
    parse_timescale,
    timescale_to_ps_multiplier,
)

NAME = "vcd"

# Parser throughput measured on a 22MB VCD: ~18 MB/s, ~7.7x file size in RAM.
# Recorded here so `doctor` can tell the user what to expect on big files.
THROUGHPUT_MB_PER_S = 18.0
MEMORY_FACTOR = 7.7


def available() -> bool:
    """The VCD backend is always available."""
    return True


def parse_vcd(filepath: str) -> ParsedVCD:
    """Parse a VCD file into structured data.

    Two things keep this fast enough for multi-hundred-megabyte dumps:

    - Once `$enddefinitions` is seen, every line goes straight to a body fast
      path keyed on the first character, instead of falling through the whole
      header `startswith` chain (that chain costs more than reading the line).
    - Changes land in `SignalChanges` (parallel arrays, see store.py) rather
      than one object per change, which keeps the pickle cache small enough to
      load in a fraction of a parse.

    The header part is a plain, readable section walk: `$date`, `$version`,
    `$timescale`, `$var`, `$scope`, `$upscope`.
    """
    vcd = ParsedVCD()
    vcd.source_path = os.path.abspath(filepath)
    vcd.source_format = "vcd"
    vcd.backend = NAME
    current_time = 0
    stack: List[str] = []
    active_section = None  # For multi-line header sections ($date, $version, $timescale)
    section_buffer: List[str] = []

    id_map = vcd.id_to_signal
    store = vcd.signals
    ps_per_unit = 1.0
    in_body = False

    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n').rstrip('\r')

            # --- Body: time markers and value changes only ---
            if in_body:
                head = line[0] if line else ''
                if head == '#':
                    try:
                        current_time = int(int(line[1:]) * ps_per_unit)
                        if current_time > vcd.max_time:
                            vcd.max_time = current_time
                    except ValueError:
                        pass
                elif head in '01xXzZ':
                    # Both "0id" (no space) and "0 id" (with space) resolve to
                    # the same value/id after stripping, so no branching needed.
                    id_code = line[1:].strip()
                    name = id_map.get(id_code)
                    if name is not None:
                        store[name].append(current_time, head.lower())
                elif head == 'b' or head == 'B':
                    m = _VECTOR_CHANGE_RE.match(line)
                    if m:
                        name = id_map.get(m.group(2))
                        if name is not None:
                            store[name].append(current_time, m.group(1).lower())
                elif head == 'r' or head == 'R':
                    m = _REAL_CHANGE_RE.match(line)
                    if m:
                        name = id_map.get(m.group(2))
                        if name is not None:
                            store[name].append(current_time, m.group(1))
                continue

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
                        ps_per_unit = vcd.timescale_ps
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
                    ps_per_unit = vcd.timescale_ps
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
                    if id_code not in id_map:
                        id_map[id_code] = full_name
                    vcd.signal_widths[full_name] = width
                    store[full_name] = SignalChanges()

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
                in_body = True

    return vcd


def load(path: str, **kwargs) -> ParsedVCD:
    """Backend entry point: parse a VCD file eagerly."""
    return parse_vcd(path)


# ---------------------------------------------------------------------------
# FSDB fallback through fsdb2vcd (only when NPI is unavailable)
# ---------------------------------------------------------------------------

def find_fsdb2vcd() -> Optional[str]:
    """Find fsdb2vcd executable in PATH or common Verdi install locations."""
    from shutil import which
    result = which('fsdb2vcd')
    if result:
        return result

    candidates = [
        os.environ.get('VERDI_HOME', ''),
        os.environ.get('NOVAS_HOME', ''),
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
            "No FSDB reader available on this machine: pynpi (Verdi NPI) was not "
            "importable and fsdb2vcd is not on PATH. Either run on a Verdi machine, "
            "or convert the FSDB to VCD first and pass the .vcd file. "
            "Run `python wf.py doctor` for details."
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
