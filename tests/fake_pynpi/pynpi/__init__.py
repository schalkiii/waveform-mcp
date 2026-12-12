"""A stand-in for Verdi's pynpi, shaped like the surface the adapter probes.

It exists so the NPI backend can be tested on a machine without Verdi: the
adapter is exercised for real (import, discovery, unit conversion, lazy
loading, value normalisation), only the data source is swapped for a VCD that
the test already knows the answers for.

Data comes from the VCD named by $FAKE_PYNPI_VCD. Like the real thing, this
fake reports timestamps in the dump's own unit (ns here) and hands back
VCD-style 'b...' values.
"""

import os

_OPEN = []


class _Sig:
    def __init__(self, name, width):
        self.name = name
        self.width = width


class _Scope:
    def __init__(self, name, sigs):
        self.name = name
        self._sigs = sigs

    def sig_iter(self):
        return iter(self._sigs)

    def scope_iter(self):
        return iter(())


class _Fsdb:
    def __init__(self, path):
        import sys
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        src = os.path.join(root, "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from waveform_debug.core import parse_vcd

        self.path = path
        source = os.environ.get("FAKE_PYNPI_VCD") or path
        self._vcd = parse_vcd(source)
        self._sigs = [_Sig(name, width)
                      for name, width in sorted(self._vcd.signal_widths.items())]
        self._top = _Scope("TOP", self._sigs)

    # -- the API the backend probes ---------------------------------------
    def scale_unit(self):
        return "ns"

    def min_time(self):
        return 0

    def max_time(self):
        return self._vcd.max_time / 1000.0  # ps -> ns, keeping the fraction

    def top_scope(self):
        return self._top

    def sig_by_name(self, name):
        for sig in self._sigs:
            if sig.name == name:
                return sig
        return None


class npisys:
    initialized = 0
    ended = 0

    @staticmethod
    def init(args=None):
        npisys.initialized += 1

    @staticmethod
    def end():
        npisys.ended += 1


class waveform:
    class VctFormat_e:
        ObjTypeVal = "obj"

    @staticmethod
    def open(path):
        fsdb = _Fsdb(path)
        _OPEN.append(fsdb)
        return fsdb

    @staticmethod
    def close(fsdb):
        if fsdb in _OPEN:
            _OPEN.remove(fsdb)

    @staticmethod
    def sig_hdl_value_between(sig, t_start, t_end, fmt=None):
        fsdb = _OPEN[-1]
        lo, hi = float(t_start) * 1000, float(t_end) * 1000  # ns -> ps
        return [(c.time / 1000.0, "b" + c.value)
                for c in fsdb._vcd.signals[sig.name]
                if lo <= c.time <= hi]
