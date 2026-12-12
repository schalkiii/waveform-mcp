#!/usr/bin/env python3
"""
Backend selection for waveform reading.

Two readers, same output contract:

  npi  — Verdi NPI (pynpi), FSDB native, random access. Preferred on an EDA
         machine: no conversion, no full-file parse.
  vcd  — pure-stdlib streaming parser. Always available; the fallback for
         Windows dev boxes and CI where Verdi does not exist.

`open_waveform()` picks by file extension and by what is actually importable,
and records the choice in `ParsedVCD.backend` so callers can report it.
"""

import os
from pathlib import Path
from typing import Dict, Any, Optional

from ..core import ParsedVCD
from . import npi, vcd

BACKENDS = {"vcd": vcd, "npi": npi}


def select_backend(path: str, prefer: Optional[str] = None) -> str:
    """Decide which reader to use for `path` without opening it."""
    if prefer:
        if prefer not in BACKENDS:
            raise ValueError(f"unknown backend {prefer!r}; choose from {sorted(BACKENDS)}")
        return prefer
    ext = Path(path).suffix.lower()
    if ext == ".fsdb":
        return "npi" if npi.available() else "vcd"
    return "vcd"


def open_waveform(path: str, prefer: Optional[str] = None) -> ParsedVCD:
    """Read a waveform file with the best available backend.

    `.fsdb` goes through NPI when importable; otherwise it falls back to
    `fsdb2vcd` + the VCD parser, and raises a self-explaining error when
    neither is possible.
    """
    if not os.path.exists(path):
        raise FileNotFoundError(f"waveform file not found: {path}")
    backend = select_backend(path, prefer)
    if backend == "npi":
        return npi.load(path)
    # VCD path, possibly after converting an FSDB we cannot read natively.
    target = path
    converted = None
    if Path(path).suffix.lower() == ".fsdb":
        converted = vcd.fsdb_to_vcd(path)
        target = converted
    try:
        parsed = vcd.load(target)
    finally:
        if converted and os.path.exists(converted):
            try:
                os.remove(converted)
            except OSError:
                pass
    return parsed


def availability_report() -> Dict[str, Any]:
    """What this machine can read. Used by `doctor` and by error messages."""
    report: Dict[str, Any] = {
        "vcd": {"available": True, "note": "pure stdlib, always usable"},
        "npi": {"available": npi.available()},
    }
    if report["npi"]["available"]:
        report["npi"]["note"] = "FSDB read directly through Verdi NPI"
    else:
        report["npi"]["note"] = "pynpi not importable (no Verdi on this machine?)"
        fsdb2vcd = vcd.find_fsdb2vcd()
        report["npi"]["fsdb2vcd"] = fsdb2vcd
        if fsdb2vcd:
            report["npi"]["fallback"] = "fsdb -> vcd conversion via fsdb2vcd"
    return report
