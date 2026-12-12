#!/usr/bin/env python3
"""Per-signal change storage as parallel arrays instead of one object per change.

A real RTL dump easily holds a couple of million value changes. Storing one
`SignalChange` each makes three things expensive: the parse (object creation),
the pickle cache (pickling those objects) and memory. Storing three parallel
arrays — time, value code, small value table — keeps the same information in a
fraction of the space, and loading it back from cache becomes a memcpy.

`SignalChanges` is a drop-in for `list[SignalChange]`: len(), indexing, slicing,
iteration and bisect all behave the same, and `SignalChange` objects are built
only when someone actually reads an entry. Byte counts and codes are native
endianness, so a cache file is only portable between identical machines; the
cache is invalidated by schema version anyway.
"""

from array import array
from typing import Any, Dict, Iterator, List, Optional, Sequence

_CHANGE_CLS = None


def _change_class():
    """The lightweight per-change record, imported lazily to avoid a cycle."""
    global _CHANGE_CLS
    if _CHANGE_CLS is None:
        from .core import SignalChange
        _CHANGE_CLS = SignalChange
    return _CHANGE_CLS


class SignalChanges:
    """Sorted list of (time_ps, value) changes for one signal."""

    __slots__ = ("_times", "_codes", "_values", "_index")

    def __init__(self, times: bytes = b"", codes: bytes = b"",
                 values: Sequence[str] = ()):
        self._times = array("q")
        self._times.frombytes(times)
        self._codes = array("I")
        self._codes.frombytes(codes)
        self._values: List[str] = list(values)
        self._index: Dict[str, int] = {v: i for i, v in enumerate(self._values)}

    # ------------------------------------------------------------------
    # Building (parse time)
    # ------------------------------------------------------------------
    def append(self, time_ps: int, value: str) -> None:
        code = self._index.get(value)
        if code is None:
            code = len(self._values)
            self._values.append(value)
            self._index[value] = code
        self._times.append(time_ps)
        self._codes.append(code)

    # ------------------------------------------------------------------
    # Bulk read-only views, for whole-dump scans
    # ------------------------------------------------------------------
    @property
    def times(self) -> array:
        return self._times

    def distinct_values(self) -> List[str]:
        return list(self._values)

    def has_unknown(self) -> bool:
        """True if any value this signal ever held contains x or z."""
        for value in self._values:
            if "x" in value or "z" in value or "X" in value or "Z" in value:
                return True
        return False

    def value_at_or_before(self, time_ps: int) -> Optional[str]:
        """Binary search for the value held at a time, without building objects."""
        lo, hi = 0, len(self._times) - 1
        result = None
        times = self._times
        codes = self._codes
        while lo <= hi:
            mid = (lo + hi) // 2
            if times[mid] <= time_ps:
                result = self._values[codes[mid]]
                lo = mid + 1
            else:
                hi = mid - 1
        return result

    # ------------------------------------------------------------------
    # Sequence protocol
    # ------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._times)

    def __bool__(self) -> bool:
        return len(self._times) > 0

    def __iter__(self) -> Iterator[Any]:
        cls = _change_class()
        times = self._times
        codes = self._codes
        values = self._values
        for i in range(len(times)):
            yield cls(times[i], values[codes[i]])

    def __getitem__(self, key):
        cls = _change_class()
        if isinstance(key, slice):
            return [cls(self._times[i], self._values[self._codes[i]])
                    for i in range(*key.indices(len(self._times)))]
        return cls(self._times[key], self._values[self._codes[key]])

    def __repr__(self) -> str:
        return f"SignalChanges({len(self._times)} changes, {len(self._values)} values)"

    # ------------------------------------------------------------------
    # Pickle: only the arrays and the table go to disk
    # ------------------------------------------------------------------
    def __getstate__(self):
        return (self._times.tobytes(), self._codes.tobytes(), self._values)

    def __setstate__(self, state):
        times, codes, values = state
        self._times = array("q")
        self._times.frombytes(times)
        self._codes = array("I")
        self._codes.frombytes(codes)
        self._values = values
        self._index = {v: i for i, v in enumerate(values)}
