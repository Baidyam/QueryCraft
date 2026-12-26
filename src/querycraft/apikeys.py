"""API keys: creation and revocation (admin) and lookup (service).

A key looks like ``qc_<43 url-safe chars>`` (256 random bits). Only its SHA-256
hash is stored. The service looks keys up by hash with the read-only app role
and caches the answer for ``cache_seconds``, so a revocation takes effect
within that time without a database query on every request.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row

from querycraft.config import ConfigError, Settings
from querycraft.pools import Connector, as_connector

KEY_PREFIX = "qc_"
_SHOWN_PREFIX = 10  # "qc_" + 7 chars: enough to identify a key, useless to an attacker


@dataclass(frozen=True)
class ApiKey:
    id: str
    prefix: str
    user_id: str
    name: str
    rate_per_minute: int
    daily_budget_usd: float


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# ----------------------------------------------------------------- admin side


def create_key(
    settings: Settings,
    *,
    user_id: str,
    name: str,
    rate_per_minute: int = 20,
    daily_budget_usd: float = 0.50,
    expires_at: datetime | None = None,
) -> tuple[str, str]:
    """Create a key. Returns (plaintext key, prefix). The plaintext is never stored."""
    from querycraft.migrate import audit_admin_url

    if not user_id.strip() or not name.strip():
        raise ConfigError("a key needs a user id and a name")
    key = generate_key()
    prefix = key[:_SHOWN_PREFIX]
    with psycopg.connect(audit_admin_url(settings), connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO auth.api_keys (prefix, key_hash, user_id, name, rate_per_minute,"
            " daily_budget_usd, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (prefix, hash_key(key), user_id, name, rate_per_minute, daily_budget_usd, expires_at),
        )
    return key, prefix


def list_keys(settings: Settings) -> list[dict[str, Any]]:
    from querycraft.migrate import audit_admin_url

    with psycopg.connect(audit_admin_url(settings), row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT k.prefix, k.user_id, k.name, k.rate_per_minute, k.daily_budget_usd,"
            " k.created_at, k.expires_at, r.revoked_at"
            " FROM auth.api_keys k LEFT JOIN auth.api_key_revocations r ON r.key_id = k.id"
            " ORDER BY k.created_at"
        ).fetchall()


def revoke_key(settings: Settings, prefix: str, reason: str | None = None) -> None:
    from querycraft.migrate import audit_admin_url

    with psycopg.connect(audit_admin_url(settings)) as conn:
        row = conn.execute("SELECT id FROM auth.api_keys WHERE prefix = %s", (prefix,)).fetchone()
        if row is None:
            raise ConfigError(f"no key with prefix '{prefix}'")
        conn.execute(
            "INSERT INTO auth.api_key_revocations (key_id, reason) VALUES (%s, %s)"
            " ON CONFLICT (key_id) DO NOTHING",
            (row[0], reason),
        )


# --------------------------------------------------------------- service side


class KeyStore:
    """Validate keys and read per-user spend, with the read-only app role."""

    def __init__(
        self,
        target: str | Connector,
        *,
        cache_seconds: float = 60.0,
        spend_cache_seconds: float = 0.0,
    ) -> None:
        """`target`: the app-role URL or a pool's connector.

        `spend_cache_seconds`: reuse a user's spent-today figure for this long.
        The sum covers every question the user asked today, so without it each
        request costs more than the last (the load test measured 7.7 ms per
        check at 16k questions). The budget check can then lag by that many
        seconds of one user's spend, which the rate limit bounds.
        """
        self.connect = as_connector(target)
        self.cache_seconds = cache_seconds
        self.spend_cache_seconds = spend_cache_seconds
        self._spend: dict[str, tuple[float, float]] = {}
        self._cache: dict[str, tuple[float, ApiKey | None]] = {}
        self._lock = threading.Lock()

    def lookup(self, key: str) -> ApiKey | None:
        """The key's record if it exists, is not revoked and has not expired."""
        if not key.startswith(KEY_PREFIX) or len(key) > 100:
            return None
        h = hash_key(key)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(h)
        if hit is not None and now - hit[0] < self.cache_seconds:
            return hit[1]
        found = self._fetch(h)
        with self._lock:
            if len(self._cache) > 10_000:  # bound memory against random-key floods
                self._cache.clear()
            self._cache[h] = (now, found)
        return found

    def _fetch(self, key_hash: str) -> ApiKey | None:
        with self.connect() as c, c.cursor(row_factory=dict_row) as conn:
            row = conn.execute(
                "SELECT k.id, k.prefix, k.user_id, k.name, k.rate_per_minute, k.daily_budget_usd"
                " FROM auth.api_keys k"
                " WHERE k.key_hash = %s"
                "   AND (k.expires_at IS NULL OR k.expires_at > now())"
                "   AND NOT EXISTS"
                "     (SELECT 1 FROM auth.api_key_revocations r WHERE r.key_id = k.id)",
                (key_hash,),
            ).fetchone()
        if row is None:
            return None
        return ApiKey(
            id=str(row["id"]),
            prefix=row["prefix"],
            user_id=row["user_id"],
            name=row["name"],
            rate_per_minute=int(row["rate_per_minute"]),
            daily_budget_usd=float(row["daily_budget_usd"]),
        )

    def spent_today(self, user_id: str) -> float:
        """LLM spend recorded for this user since midnight UTC (from the audit trail)."""
        now = time.monotonic()
        with self._lock:
            hit = self._spend.get(user_id)
        if hit is not None and now - hit[0] < self.spend_cache_seconds:
            return hit[1]
        spent = self._sum_today(user_id)
        with self._lock:
            if len(self._spend) > 10_000:
                self._spend.clear()
            self._spend[user_id] = (now, spent)
        return spent

    def _sum_today(self, user_id: str) -> float:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM audit.queries"
                " WHERE user_id = %s AND created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')"
                " AT TIME ZONE 'UTC'",
                (user_id,),
            ).fetchone()
        value = row[0] if row else 0
        return float(value) if isinstance(value, Decimal | int | float) else 0.0
