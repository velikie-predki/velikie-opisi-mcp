from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import monotonic
from typing import Callable


class PresetCache:
    """Small, process-local cache owned by one website client/session."""

    def __init__(self, ttl: float = 3600, capacity: int = 128):
        self.ttl = ttl
        self.capacity = capacity
        self._entries: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._lock = RLock()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def read(self, key: str, load: Callable[[], dict], required_title: str = "") -> dict:
        # Serialize preset reads/writes so a concurrent save cannot leave a stale
        # response in the cache, or concurrent misses fetch the same preset twice.
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                expires, value = cached
                found = not required_title or any(
                    row.get("title") == required_title for row in value.get("table", []))
                if monotonic() < expires and found:
                    self._entries.move_to_end(key)
                    return deepcopy(value)
                del self._entries[key]
            try:
                value = load()
            except Exception:
                # In particular, a missing named preset invalidates its cached
                # catalogue. Failures are never cached or automatically retried.
                self._entries.clear()
                raise
            self._entries[key] = (monotonic() + self.ttl, deepcopy(value))
            while len(self._entries) > self.capacity:
                self._entries.popitem(last=False)
            return value

    def mutate(self, write: Callable[[], dict]) -> dict:
        with self._lock:
            self._entries.clear()
            try:
                return write()
            finally:
                # Even a timeout can mean the website accepted the change.
                self._entries.clear()
