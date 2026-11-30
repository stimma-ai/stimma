"""Prepared programs, cached in memory by the inputs that produced them.

A prompt's entry is keyed by everything that shaped it (slots.prepare: the prompt as read,
the reader's version and model, the vocabulary). Asking again with the same inputs never calls
the model. Entries live in a bounded in-memory LRU cache so prompt text is never written to disk.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Generic, Optional, TypeVar

_KEY = re.compile(r"[0-9a-f]{32}")   # what program_key() makes; keys also arrive from clients

T = TypeVar("T")

MAX_ROOT_CACHES = 64
PROGRAM_CACHE_MAX = 512


class MemoryLRU(Generic[T]):
    """Thread-safe bounded LRU cache."""

    def __init__(self, max_entries: int):
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, T]" = OrderedDict()

    def get(self, key: str) -> Optional[T]:
        with self._lock:
            if key not in self._entries:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def put(self, key: str, value: T) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_STORES_LOCK = threading.Lock()
_STORES: "OrderedDict[str, MemoryLRU[Dict[str, Any]]]" = OrderedDict()


def _cache_for_root(root: Path, max_entries: int) -> MemoryLRU[Dict[str, Any]]:
    key = str(root)
    with _STORES_LOCK:
        cache = _STORES.get(key)
        if cache is None or cache.max_entries != max_entries:
            cache = MemoryLRU[Dict[str, Any]](max_entries)
            _STORES[key] = cache
        _STORES.move_to_end(key)
        while len(_STORES) > MAX_ROOT_CACHES:
            _STORES.popitem(last=False)
        return cache


def valid_key(key: Any) -> bool:
    return isinstance(key, str) and _KEY.fullmatch(key) is not None


def program_key(parts: Dict[str, Any]) -> str:
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


class ProgramStore:
    def __init__(self, root: Path, *, max_entries: int = PROGRAM_CACHE_MAX):
        self.root = Path(root)
        self._cache = _cache_for_root(self.root, max_entries)

    def _validate_key(self, key: str) -> str:
        if not valid_key(key):  # never an invalid key
            raise ValueError(f"not a program key: {key!r}")
        return key

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        if not valid_key(key):
            return None
        entry = self._cache.get(key)
        return copy.deepcopy(entry) if isinstance(entry, dict) else None

    def put(self, key: str, entry: Dict[str, Any]) -> None:
        validated = self._validate_key(key)
        self._cache.put(validated, copy.deepcopy(entry))

