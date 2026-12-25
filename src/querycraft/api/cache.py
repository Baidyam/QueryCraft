"""Answer cache: the same question against the same prompt, glossary, model and
data returns the stored answer without calling the LLM.

The key includes every input that changes the answer: the normalized question,
the prompt and glossary fingerprints, the primary model and DATA_VERSION (bump
it when the data is reloaded). Only successful outcomes (answered, clarify) are
cached; failures are always retried.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Protocol

CACHEABLE = {"answered", "clarify"}


def normalize_question(q: str) -> str:
    q = re.sub(r"\s+", " ", q.strip().lower())
    return q.rstrip(" ?.!")


def cache_key(question: str, *, prompt_hash: str, glossary_hash: str, model: str, data: str) -> str:
    parts = [normalize_question(question), prompt_hash, glossary_hash, model, data]
    return "qc:ans:" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class AnswerCache(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...
    def set(self, key: str, value: dict[str, Any], ttl: int) -> None: ...


class MemoryCache:
    """Bounded LRU with expiry, for one process."""

    def __init__(self, max_items: int = 1000) -> None:
        self.max_items = max_items
        self._items: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            if item[0] < time.monotonic():
                del self._items[key]
                return None
            self._items.move_to_end(key)
            return item[1]

    def set(self, key: str, value: dict[str, Any], ttl: int) -> None:
        with self._lock:
            self._items[key] = (time.monotonic() + ttl, value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)


class RedisCache:
    def __init__(self, client: Any) -> None:
        self.client = client

    def get(self, key: str) -> dict[str, Any] | None:
        raw = self.client.get(key)
        return json.loads(raw) if raw else None

    def set(self, key: str, value: dict[str, Any], ttl: int) -> None:
        self.client.set(key, json.dumps(value), ex=ttl)
