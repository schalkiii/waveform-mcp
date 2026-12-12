#!/usr/bin/env python3
"""
Storage for signal change lists.

Only one thing lives here: a mapping that can answer "which signals exist?"
cheaply and defer reading their change lists until something asks. The VCD
reader fills every entry during parsing, so it stays a plain dict. The FSDB
reader hands back one of these instead, because materializing every signal of
a chip-level dump would throw away the reason for using Verdi in the first
place.
"""

from collections.abc import Mapping
from typing import Dict, Iterator, List, Optional


class SignalStore(Mapping):
    """Mapping of signal name -> change list, materialized on demand.

    `count(name)` returns the change count without forcing materialization
    when it is already known, and None when the only way to know is to load
    the signal. Callers must treat None as "unknown", never as zero.
    """

    def __init__(self, names, loader=None, counts: Optional[Dict[str, int]] = None):
        self._names: List[str] = list(names)
        self._name_set = set(self._names)
        self._loader = loader
        self._counts = counts
        self._cache: Dict[str, list] = {}

    # -- Mapping protocol ---------------------------------------------------
    def __getitem__(self, name: str) -> list:
        cache = self._cache
        if name in cache:
            return cache[name]
        if name not in self._name_set:
            raise KeyError(name)
        changes = self._loader(name) if self._loader is not None else []
        cache[name] = changes
        return changes

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def __contains__(self, name: object) -> bool:
        return name in self._name_set

    # -- Extras -------------------------------------------------------------
    def get(self, name: str, default=None):
        try:
            return self[name]
        except KeyError:
            return default

    def count(self, name: str) -> Optional[int]:
        """Change count if known for free, else None."""
        cached = self._cache.get(name)
        if cached is not None:
            return len(cached)
        if self._counts is not None:
            return self._counts.get(name)
        return None

    def materialized(self) -> int:
        """How many signals are currently held in memory."""
        return len(self._cache)

    def loaded_names(self) -> List[str]:
        return list(self._cache)
