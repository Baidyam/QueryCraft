"""Per-key rate limiting: a fixed one-minute window per key.

Redis when REDIS_URL is set (shared by every instance of the service), else an
in-process counter (correct for one process, e.g. local development).
A fixed window allows up to 2x the limit across a window boundary; that is
acceptable for abuse protection, and the daily budget caps spend regardless.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Protocol


class RateLimiter(Protocol):
    def hit(self, key_id: str, limit: int) -> tuple[bool, int]:
        """Count one request. Returns (allowed, seconds until the window resets)."""
        ...


def _window(now: float) -> tuple[int, int]:
    minute = int(now // 60)
    return minute, 60 - int(now % 60)


class MemoryRateLimiter:
    def __init__(self) -> None:
        self._counts: dict[tuple[str, int], int] = {}
        self._lock = threading.Lock()

    def hit(self, key_id: str, limit: int) -> tuple[bool, int]:
        minute, reset = _window(time.time())
        with self._lock:
            # Drop old windows so memory stays bounded.
            for k in [k for k in self._counts if k[1] < minute]:
                del self._counts[k]
            n = self._counts.get((key_id, minute), 0) + 1
            self._counts[(key_id, minute)] = n
        return n <= limit, reset


class RedisRateLimiter:
    def __init__(self, client: Any) -> None:
        self.client = client

    def hit(self, key_id: str, limit: int) -> tuple[bool, int]:
        minute, reset = _window(time.time())
        k = f"qc:rl:{key_id}:{minute}"
        pipe = self.client.pipeline()
        pipe.incr(k)
        pipe.expire(k, 120)
        n, _ = pipe.execute()
        return int(n) <= limit, reset
