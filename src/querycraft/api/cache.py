"""Answer cache: the same question against the same prompt, glossary, model and
data returns the stored answer without calling the LLM.

The key includes every input that changes the answer: the normalized question,
the prompt and glossary fingerprints, the primary model and DATA_VERSION (bump
it when the data is reloaded). Only successful outcomes (answered, clarify) are
cached; failures are always retried.

Three more mechanisms keep the cache honest under real traffic:

* Served-by index (``qc:qid:<query id>``): every answer the API returns records
  which cache entry it belongs to, so feedback on a query id can find it.
* Eviction on thumbs-down: a -1 rating removes the entry, but only if it still
  holds the answer that was rated (compared by fingerprint), and remembers the
  rejected answer (``qc:rej:<key>``) so the same SQL is not cached again for
  one TTL. A user can reject an answer; nobody is stuck with it for a day.
* Single-flight (``qc:lock:<key>``): when many identical new questions arrive
  at once, one request computes the answer and the others wait for it instead
  of each paying for the LLM. The lock expires on its own, so a crashed leader
  never blocks anyone for longer than the lock TTL.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Protocol

CACHEABLE = {"answered", "clarify"}

ANSWER_PREFIX = "qc:ans:"


def normalize_question(q: str) -> str:
    q = re.sub(r"\s+", " ", q.strip().lower())
    return q.rstrip(" ?.!")


def cache_key(question: str, *, prompt_hash: str, glossary_hash: str, model: str, data: str) -> str:
    parts = [normalize_question(question), prompt_hash, glossary_hash, model, data]
    return ANSWER_PREFIX + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _suffix(key: str) -> str:
    return key.removeprefix(ANSWER_PREFIX)


def served_key(query_id: str) -> str:
    return f"qc:qid:{query_id}"


def rejected_key(key: str) -> str:
    return f"qc:rej:{_suffix(key)}"


def lock_key(key: str) -> str:
    return f"qc:lock:{_suffix(key)}"


def answer_fingerprint(payload: dict[str, Any]) -> str:
    """What makes two answers 'the same answer': status, SQL and clarifying
    question. The prose explanation is left out: the model rewords it every
    time, but the same SQL gives the same numbers."""
    parts = [payload.get("status"), payload.get("sql"), payload.get("clarifying_question")]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


class AnswerCache(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...
    def set(self, key: str, value: dict[str, Any], ttl: int) -> None: ...
    def delete(self, key: str) -> None: ...
    def acquire(self, key: str, ttl: float) -> str | None:
        """Take a lock; return a token on success, None if someone holds it."""
        ...

    def release(self, key: str, token: str) -> None:
        """Release a lock, only if it is still ours (it may have expired)."""
        ...


class MemoryCache:
    """Bounded LRU with expiry, for one process."""

    def __init__(self, max_items: int = 1000) -> None:
        self.max_items = max_items
        self._items: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._locks: dict[str, tuple[float, str]] = {}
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

    def delete(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    def acquire(self, key: str, ttl: float) -> str | None:
        now = time.monotonic()
        with self._lock:
            held = self._locks.get(key)
            if held is not None and held[0] > now:
                return None
            token = secrets.token_hex(8)
            self._locks[key] = (now + ttl, token)
            return token

    def release(self, key: str, token: str) -> None:
        with self._lock:
            held = self._locks.get(key)
            if held is not None and held[1] == token:
                del self._locks[key]


# Delete the lock only if it still holds our token: after it expires another
# request may own it, and a plain DEL would remove their lock.
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class RedisCache:
    def __init__(self, client: Any) -> None:
        self.client = client

    def get(self, key: str) -> dict[str, Any] | None:
        raw = self.client.get(key)
        return json.loads(raw) if raw else None

    def set(self, key: str, value: dict[str, Any], ttl: int) -> None:
        self.client.set(key, json.dumps(value), ex=ttl)

    def delete(self, key: str) -> None:
        self.client.delete(key)

    def acquire(self, key: str, ttl: float) -> str | None:
        token = secrets.token_hex(8)
        ok = self.client.set(key, token, nx=True, px=max(1, int(ttl * 1000)))
        return token if ok else None

    def release(self, key: str, token: str) -> None:
        self.client.eval(_RELEASE, 1, key, token)
