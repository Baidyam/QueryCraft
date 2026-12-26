"""Database connection sources: one call per connection, or a shared pool.

Everything that talks to Postgres takes a `Connector`: a function returning a
context manager that yields a connection and gives it back when the block ends.
The CLI passes plain URLs (one connection per command, `direct`); the HTTP
service builds `Pools` once at startup and passes `pool.connection`, so a
request borrows a ready connection instead of paying for a TCP + TLS +
authentication handshake each time.

Sizing (docs/ARCHITECTURE.md, Deployment): every API instance holds up to
DB_POOL_MAX connections per pool. The roles have connection limits
(text2sql_reader: READER_CONNECTION_LIMIT, querycraft_app: 20), so
instances x DB_POOL_MAX must stay under them. A request that can't get a
connection within DB_POOL_TIMEOUT_SECONDS fails fast with PoolTimeout, which
the API turns into 503 + Retry-After rather than queueing forever.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

from querycraft.config import Settings

log = logging.getLogger(__name__)

APPLICATION_NAME = "querycraft"

Connector = Callable[[], AbstractContextManager[psycopg.Connection[Any]]]


def direct(url: str, *, autocommit: bool = False, timeout: int = 5) -> Connector:
    """A new connection per call, closed when the block ends (CLI, scripts)."""

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(
            url,
            autocommit=autocommit,
            connect_timeout=timeout,
            application_name=APPLICATION_NAME,
        )

    return connect


def as_connector(target: str | Connector) -> Connector:
    """Accept either a URL (one connection per call) or an existing connector."""
    return direct(target) if isinstance(target, str) else target


def _pool(name: str, url: str, settings: Settings, *, autocommit: bool) -> ConnectionPool:
    pool = ConnectionPool(
        url,
        name=name,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        timeout=settings.db_pool_timeout_seconds,  # wait at most this for a free connection
        max_idle=300,  # close connections idle for 5 minutes (down to min_size)
        max_lifetime=1800,  # recycle every 30 minutes: picks up failovers, frees server memory
        check=ConnectionPool.check_connection,  # a dead connection is replaced, not handed out
        kwargs={
            "autocommit": autocommit,
            "connect_timeout": 5,
            "application_name": f"{APPLICATION_NAME}-{name}",
        },
        open=False,
    )
    # Don't block startup on the database: connections are made in the
    # background and the first request waits for one (up to the timeout).
    pool.open(wait=False)
    return pool


@dataclass
class Pools:
    """The HTTP service's two pools: the read-only data role and the app role."""

    reader: ConnectionPool
    app: ConnectionPool

    @classmethod
    def from_settings(cls, settings: Settings) -> Pools:
        # Reader: autocommit, as run_readonly_query opens its own read-only
        # transaction per query and always rolls it back.
        reader = _pool("reader", settings.require_reader_url(), settings, autocommit=True)
        # App role: each block is one transaction, committed when it ends.
        app = _pool("app", settings.require_app_url(), settings, autocommit=False)
        log.info(
            "connection pools opened",
            extra={"min": settings.db_pool_min, "max": settings.db_pool_max},
        )
        return cls(reader=reader, app=app)

    def stats(self) -> dict[str, dict[str, int]]:
        keep = ("pool_size", "pool_available", "requests_waiting", "requests_errors")
        out: dict[str, dict[str, int]] = {}
        for name, pool in (("reader", self.reader), ("app", self.app)):
            s = pool.get_stats()
            out[name] = {k: int(s.get(k, 0)) for k in keep}
        return out

    def close(self) -> None:
        for pool in (self.reader, self.app):
            pool.close()
