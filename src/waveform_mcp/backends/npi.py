#!/usr/bin/env python3
"""
FSDB backend through Verdi NPI (pynpi).

On an EDA machine with Verdi installed, this is the reader to use: FSDB is
the native format, there is no conversion step, no temporary VCD, and reads
are random-access instead of "parse the whole file first".

The public Python surface of NPI differs between Verdi releases, so every
call is funnelled through the small adapter functions below and discovery is
done at runtime. When something is missing the backend raises a message that
names the exact gap and points at `wf.py doctor`, instead of failing deep
inside a query with an AttributeError.

Nothing here is imported unless an .fsdb file is actually opened, so the
VCD-only machine never touches pynpi.
"""

import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from ..core import ParsedVCD, SignalChange, _TIMESCALE_MAP, parse_timescale
from ..model import SignalStore

NAME = "npi"


# ---------------------------------------------------------------------------
# Import / availability
# ---------------------------------------------------------------------------

def _npi_python_dir() -> Optional[str]:
    for var in ("VERDI_HOME", "NOVAS_HOME"):
        home = os.environ.get(var)
        if home:
            cand = os.path.join(home, "share", "NPI", "python")
            if os.path.isdir(cand):
                return cand
    return None


def import_npi():
    """Import the pynpi modules, adding VERDI_HOME/share/NPI/python to sys.path.

    Returns (npisys, waveform, npi_fsdb_or_None). Raises RuntimeError with a
    diagnostic when the modules are not usable.
    """
    npi_dir = _npi_python_dir()
    if npi_dir and npi_dir not in sys.path:
        sys.path.append(npi_dir)
    try:
        import pynpi  # noqa: F401
    except Exception as exc:  # pragma: no cover - depends on Verdi install
        detail = []
        if not os.environ.get("VERDI_HOME") and not os.environ.get("NOVAS_HOME"):
            detail.append("VERDI_HOME / NOVAS_HOME are not set")
        if npi_dir is None:
            detail.append("$VERDI_HOME/share/NPI/python does not exist")
        else:
            detail.append(f"tried sys.path entry {npi_dir}")
        raise RuntimeError(
            "pynpi is not importable on this machine"
            + (f" ({'; '.join(detail)})" if detail else "")
            + f": {exc}. Run `python wf.py doctor` to inspect the NPI setup."
        )
    try:
        from pynpi import npisys, waveform
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            f"pynpi imported but its submodules are not usable: {exc}. "
            "Run `python wf.py doctor` and share the output."
        )
    npi_fsdb = None
    try:
        from pynpi import npi_fsdb  # low-level fallback API
    except Exception:
        pass
    return npisys, waveform, npi_fsdb


def available() -> bool:
    """True when pynpi can be imported (cheap probe, caches the answer)."""
    global _AVAILABLE
    if _AVAILABLE is None:
        try:
            import_npi()
            _AVAILABLE = True
        except Exception:
            _AVAILABLE = False
    return _AVAILABLE


_AVAILABLE: Optional[bool] = None


def api_report() -> Dict[str, Any]:
    """Describe what the installed NPI actually exposes. Used by `doctor`."""
    report: Dict[str, Any] = {
        "verdihome": os.environ.get("VERDI_HOME") or os.environ.get("NOVAS_HOME"),
        "npi_python_dir": _npi_python_dir(),
        "importable": False,
    }
    try:
        npisys, waveform, npi_fsdb = import_npi()
    except Exception as exc:
        report["error"] = str(exc)
        return report
    report["importable"] = True
    report["npisys"] = sorted(n for n in dir(npisys) if not n.startswith("_"))[:40]
    report["waveform"] = sorted(n for n in dir(waveform) if not n.startswith("_"))[:80]
    report["npi_fsdb_present"] = npi_fsdb is not None
    if npi_fsdb is not None:
        report["npi_fsdb"] = sorted(n for n in dir(npi_fsdb) if "iter" in n.lower() or "scope" in n.lower())[:40]
    for name in ("VctFormat_e", "ObjTypeVal"):
        report[f"waveform.{name}"] = hasattr(waveform, name)
    return report


# ---------------------------------------------------------------------------
# Value normalisation
# ---------------------------------------------------------------------------

_HEX_RE = re.compile(r'^[0-9a-fA-F]+$')


def _to_bin(raw: Any, width: int) -> str:
    """Normalise whatever NPI hands back into a VCD-style binary string.

    Accepts 'b1010', "1'h1F"-ish prefixes, plain ints, and single-bit
    '0'/'1'/'x'/'z'. Unknown shapes fall back to str() so a query never
    silently returns a wrong number.
    """
    if raw is None:
        return "x"
    if isinstance(raw, bool):
        return "1" if raw else "0"
    if isinstance(raw, int):
        if width <= 0:
            return bin(raw)[2:]
        return format(raw, f"0{width}b")
    s = str(raw).strip()
    if not s:
        return "x"
    low = s.lower()
    if low in ("0", "1", "x", "z"):
        return low
    # 0b1010 / b1010
    if low.startswith("0b"):
        return low[2:]
    if low[0] in ("b",):
        return low[1:]
    # 0x1f / h1f
    if low.startswith("0x") or low[0] == "h":
        digits = low[2:] if low.startswith("0x") else low[1:]
        if _HEX_RE.match(digits):
            bits = format(int(digits, 16), "b")
            return bits.zfill(width) if width > 0 else bits
    # already a 0/1/x/z vector
    if all(c in "01xz" for c in low):
        return low
    # unadorned hex digits
    if _HEX_RE.match(low) and width > 0 and len(low) * 4 <= width + 4:
        return format(int(low, 16), "b").zfill(width)
    return low


def _event_time(ev: Any) -> Optional[float]:
    """Timestamp of one NPI event, kept as float.

    Must not be truncated here: the value is in the dump's unit and still has
    to be scaled to picoseconds, so int(0.4ns) would collapse to zero.
    """
    for attr in ("time", "get_time", "t"):
        if hasattr(ev, attr):
            val = getattr(ev, attr)
            return float(val() if callable(val) else val)
    if isinstance(ev, (tuple, list)) and ev:
        return float(ev[0])
    return None


def _event_value(ev: Any) -> Any:
    for attr in ("value", "get_value", "val"):
        if hasattr(ev, attr):
            val = getattr(ev, attr)
            return val() if callable(val) else val
    if isinstance(ev, (tuple, list)) and len(ev) > 1:
        return ev[1]
    return None


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------

class NpiBackend:
    """Random-access FSDB reader on top of Verdi NPI."""

    def __init__(self, path: str, lazy: bool = True):
        self.path = os.path.abspath(path)
        self._npisys, self._waveform, self._npi_fsdb = import_npi()
        self._closed = False
        self._sig_cache: Dict[str, Any] = {}
        self._ps_per_unit = 1
        try:
            self._npisys.init(["npi_wave_probe"])
        except Exception:
            # Some installs accept no arguments; keep going either way.
            try:
                self._npisys.init([])
            except Exception as exc:
                raise RuntimeError(f"NPI init failed: {exc}")
        try:
            self._fsdb = self._waveform.open(self.path)
        except Exception as exc:
            raise RuntimeError(
                f"NPI could not open {self.path}: {exc}. "
                "Check the file is a valid FSDB and that VERDI_HOME matches the "
                "Verdi release that wrote it."
            )
        self._ps_per_unit = self._resolve_ps_per_unit()
        self._names: List[str] = []
        self._widths: Dict[str, int] = {}
        self._discover()

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._waveform.close(self._fsdb)
        except Exception:
            pass
        try:
            self._npisys.end()
        except Exception:
            pass

    def __del__(self):  # pragma: no cover - best effort
        try:
            self.close()
        except Exception:
            pass

    # -- time ---------------------------------------------------------------
    def _resolve_ps_per_unit(self) -> int:
        """Picoseconds per FSDB time unit, read from the dump's scale.

        Verdi has reported this as "ns", "1ns" and as a bare code across
        releases, so accept all three shapes and fall back to ns — the
        overwhelming default for simulation dumps.
        """
        raw = None
        for attr in ("scale_unit", "scale"):
            fn = getattr(self._fsdb, attr, None)
            if fn is None:
                continue
            try:
                raw = fn()
                break
            except Exception:
                raw = None
        text = str(raw).strip().lower() if raw is not None else ""
        digits = re.match(r'\s*(\d+)\s*([a-z]+)', text)
        if digits:
            return int(int(digits.group(1)) * _TIMESCALE_MAP.get(digits.group(2), 1))
        letters = re.search(r'([a-z]+)', text)
        if letters and letters.group(1) in _TIMESCALE_MAP:
            return int(_TIMESCALE_MAP[letters.group(1)])
        return 1000  # treat as ns

    def max_time(self) -> int:
        """Last timestamp in picoseconds."""
        try:
            return int(round(float(self._fsdb.max_time()) * self._ps_per_unit))
        except Exception:
            return 0

    def min_time(self) -> int:
        try:
            return int(round(float(self._fsdb.min_time()) * self._ps_per_unit))
        except Exception:
            return 0

    # -- discovery ----------------------------------------------------------
    def _discover(self) -> None:
        """Enumerate scopes/signals. Tries several NPI shapes, then gives up loudly."""
        names: List[str] = []
        try:
            names = self._discover_via_scopes()
        except Exception:
            names = []
        if not names:
            try:
                names = self._discover_via_signals_api()
            except Exception:
                names = []
        if not names:
            raise RuntimeError(
                "pynpi opened the FSDB but this Verdi release exposes no way I know "
                "to enumerate signals.\n"
                "Run `python wf.py doctor --dump-api` and share the JSON: the adapter "
                "needs to learn your API shape. Until then, pass an explicit list with "
                "`--signals-from FILE` (one full path per line, e.g. from Verdi's "
                "Signal List export).\n"
                f"waveform has: {', '.join(sorted(n for n in dir(self._waveform) if not n.startswith('_'))[:30])}"
            )
        self._names = names

    def _discover_via_scopes(self) -> List[str]:
        """Walk the scope tree top-down, collecting signal full paths and widths."""
        top = None
        for getter in ("top_scope", "root_scope"):
            fn = getattr(self._fsdb, getter, None)
            if fn is not None:
                try:
                    top = fn()
                    break
                except Exception:
                    top = None
        if top is None:
            fn = getattr(self._fsdb, "scope_iter", None)
            if fn is not None:
                scopes = list(fn())
                top = scopes[0] if scopes else None
        if top is None:
            raise RuntimeError("no top scope")

        def name_of(obj) -> str:
            for attr in ("name", "get_name"):
                if hasattr(obj, attr):
                    val = getattr(obj, attr)
                    try:
                        return str(val() if callable(val) else val)
                    except Exception:
                        continue
            return ""

        out: List[str] = []
        stack: List[Tuple[str, Any]] = [("", top)]
        seen = 0
        while stack and seen < 2_000_000:
            prefix, scope = stack.pop()
            scope_name = name_of(scope)
            if not prefix and scope_name.upper() == "TOP":
                full_scope = ""          # VCD-style paths omit the top scope
            else:
                full_scope = f"{prefix}.{scope_name}" if prefix else scope_name

            sig_iter = None
            for attr in ("sig_iter", "signal_iter", "signals"):
                if hasattr(scope, attr):
                    sig_iter = getattr(scope, attr)
                    break
            if sig_iter is not None:
                items = sig_iter() if callable(sig_iter) else sig_iter
                for sig in items:
                    seen += 1
                    sname = name_of(sig)
                    if not sname:
                        continue
                    full = f"{full_scope}.{sname}" if full_scope else sname
                    out.append(full)
                    width = 0
                    for attr in ("width", "get_width", "size"):
                        if hasattr(sig, attr):
                            val = getattr(sig, attr)
                            try:
                                width = int(val() if callable(val) else val)
                            except Exception:
                                width = 0
                            break
                    self._widths[full] = width
                    self._sig_cache[full] = sig

            for attr in ("scope_iter", "child_iter", "scopes"):
                if hasattr(scope, attr):
                    child_iter = getattr(scope, attr)
                    for child in (child_iter() if callable(child_iter) else child_iter):
                        stack.append((full_scope, child))
                    break
        return out

    def _discover_via_signals_api(self) -> List[str]:
        out: List[str] = []
        for attr in ("signal_iter", "sig_iter", "all_signals"):
            if hasattr(self._fsdb, attr):
                fn = getattr(self._fsdb, attr)
                for sig in (fn() if callable(fn) else fn):
                    name = None
                    for a in ("full_name", "get_full_name", "name"):
                        if hasattr(sig, a):
                            val = getattr(sig, a)
                            name = str(val() if callable(val) else val)
                            break
                    if name:
                        out.append(name)
                        self._sig_cache[name] = sig
                        self._widths[name] = 0
        return out

    # -- queries ------------------------------------------------------------
    def _sig(self, name: str):
        if name in self._sig_cache:
            return self._sig_cache[name]
        try:
            sig = self._fsdb.sig_by_name(name)
        except Exception as exc:
            raise KeyError(f"signal not found in FSDB: {name} ({exc})")
        if sig is None:
            raise KeyError(f"signal not found in FSDB: {name}")
        self._sig_cache[name] = sig
        return sig

    def changes(self, name: str) -> List[SignalChange]:
        """All value changes of one signal, in picoseconds."""
        sig = self._sig(name)
        fmt = None
        for cand in ("VctFormat_e",):
            holder = getattr(self._waveform, cand, None)
            if holder is not None and hasattr(holder, "ObjTypeVal"):
                fmt = holder.ObjTypeVal
                break
        # Ask for the whole dump, expressed in the dump's own unit. Float
        # division on purpose: integer division would clip the last unit.
        args = [sig, self.min_time() / self._ps_per_unit,
                self.max_time() / self._ps_per_unit]
        if fmt is not None:
            args.append(fmt)
        try:
            raw = self._waveform.sig_hdl_value_between(*args)
        except Exception as exc:
            raise RuntimeError(
                f"NPI value query failed for {name}: {exc}. "
                "Run `wf.py doctor --dump-api` if this is an API-shape mismatch."
            )
        width = self._widths.get(name, 0)
        out: List[SignalChange] = []
        for ev in raw or []:
            t = _event_time(ev)
            if t is None:
                continue
            out.append(SignalChange(int(round(float(t) * self._ps_per_unit)),
                                    _to_bin(_event_value(ev), width)))
        out.sort(key=lambda c: c.time)
        return out

    # -- contract used by core ---------------------------------------------
    def signal_names(self) -> List[str]:
        return self._names

    def signal_width(self, name: str) -> int:
        return self._widths.get(name, 0)

    def modules(self) -> Dict[str, List[str]]:
        """Derive scope -> signals from the flat name list (no extra NPI calls)."""
        mods: Dict[str, List[str]] = {}
        for name in self._names:
            mod = name.rsplit(".", 1)[0] if "." in name else "(top)"
            mods.setdefault(mod, []).append(name)
        return mods

    def change_count(self, name: str) -> Optional[int]:
        """Unknown without a scan; core treats None as 'not known cheaply'."""
        return None


def load(path: str, lazy: bool = True) -> ParsedVCD:
    """Open an FSDB and expose it as a lazy ParsedVCD."""
    backend = NpiBackend(path)
    names = backend.signal_names()
    store = SignalStore(names, loader=backend.changes, counts=None)
    parsed = ParsedVCD(
        signals=store,
        signal_widths={n: backend.signal_width(n) for n in names},
        modules=backend.modules(),
        module_hierarchy=[],
        max_time=backend.max_time(),
        timescale="ps",
        timescale_ps=1,
        date="",
        version="",
        source_path=backend.path,
        source_format="fsdb",
        backend=NAME,
    )
    parsed.module_hierarchy = sorted(parsed.modules.keys())
    parsed.backend_handle = backend  # kept alive so close() runs on teardown
    return parsed
