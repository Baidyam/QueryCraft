"""Prometheus metrics for the HTTP service.

Served on a separate port (METRICS_PORT, e.g. 9100) that is reachable only
inside the deployment network, never on the public API port: metrics reveal
traffic, error rates and capacity, which is useful to an attacker.

The audit database already answers "what happened to question X?". Metrics
answer "how is the service doing right now?" cheaply, every few seconds, for
alerts: request rates, error ratios, latency percentiles, cache behaviour,
pool saturation and dependency failures.

Labels are kept low-cardinality: the route *template* (`/v1/queries/{query_id}`),
never the raw path, and no user ids (those belong in the audit trail).
"""

from __future__ import annotations

import logging
import socketserver
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING, Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from prometheus_client import REGISTRY, Counter, Histogram, make_wsgi_app
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

if TYPE_CHECKING:
    from fastapi import Request, Response

    from querycraft.pools import Pools

log = logging.getLogger(__name__)

HTTP_REQUESTS = Counter(
    "querycraft_http_requests_total",
    "HTTP requests by route template, method and status code.",
    ["route", "method", "status"],
)
HTTP_LATENCY = Histogram(
    "querycraft_http_request_duration_seconds",
    "HTTP request duration by route template.",
    ["route"],
    # Cache hits take milliseconds, LLM answers take seconds.
    buckets=(0.005, 0.025, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 90),
)
ASK_OUTCOMES = Counter(
    "querycraft_ask_total",
    "Answered questions by status and where the answer came from.",
    ["status", "source"],  # source: llm | cache | coalesced
)
CACHE_EVENTS = Counter(
    "querycraft_cache_events_total",
    "Answer cache events.",
    ["event"],  # hit | miss | coalesced | stored | evicted | rejected_not_stored | wait_timeout
)
LLM_COST = Counter("querycraft_llm_cost_usd_total", "LLM spend of answered questions, USD.")
TIME_TO_CONTENT = Histogram(
    "querycraft_time_to_content_seconds",
    "Time from the request until the user has something to read: the whole "
    "answer on /v1/ask; the first table, answer text or final response on "
    "/v1/ask/stream.",
    ["endpoint"],  # ask | stream
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 1.5, 2, 3, 4, 5, 7.5, 10, 20, 40),
)
DEPENDENCY_ERRORS = Counter(
    "querycraft_dependency_errors_total",
    "Failed calls to a dependency that the service tolerated or reported.",
    ["dependency"],  # redis | audit_db | reader_db
)

# Metric names the alert rules rely on (checked by a test).
EXPORTED = {
    "querycraft_http_requests_total",
    "querycraft_http_request_duration_seconds",
    "querycraft_ask_total",
    "querycraft_cache_events_total",
    "querycraft_llm_cost_usd_total",
    "querycraft_dependency_errors_total",
    "querycraft_time_to_content_seconds",
    "querycraft_db_pool_size",
    "querycraft_db_pool_available",
    "querycraft_db_pool_requests_waiting",
}


class PoolCollector(Collector):
    """Reads pool statistics at scrape time (no background thread)."""

    def __init__(self) -> None:
        self.pools: Pools | None = None

    def collect(self) -> Iterator[GaugeMetricFamily]:
        size = GaugeMetricFamily(
            "querycraft_db_pool_size", "Open connections per pool.", labels=["pool"]
        )
        available = GaugeMetricFamily(
            "querycraft_db_pool_available", "Idle connections per pool.", labels=["pool"]
        )
        waiting = GaugeMetricFamily(
            "querycraft_db_pool_requests_waiting",
            "Requests waiting for a connection (above 0 for long = saturated).",
            labels=["pool"],
        )
        if self.pools is not None:
            for name, s in self.pools.stats().items():
                size.add_metric([name], s["pool_size"])
                available.add_metric([name], s["pool_available"])
                waiting.add_metric([name], s["requests_waiting"])
        yield from (size, available, waiting)


POOLS = PoolCollector()
REGISTRY.register(POOLS)


def route_of(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "unmatched"


async def track(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Any:
    """Middleware: count and time every request by route template."""
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = route_of(request)
        if not route.startswith("/static"):
            HTTP_REQUESTS.labels(route, request.method, str(status)).inc()
            HTTP_LATENCY.labels(route).observe(time.perf_counter() - start)


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True

    def server_bind(self) -> None:
        # http.server's server_bind does a reverse-DNS lookup of the bind
        # address (socket.getfqdn), which can hang for tens of seconds where
        # DNS is slow. The metrics port doesn't need a server name.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)
        self.setup_environ()


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass  # one line per scrape every 15 s is noise


def serve(port: int, addr: str = "0.0.0.0") -> Callable[[], None]:  # noqa: S104
    """Start the metrics endpoint on its own port (internal network only);
    returns a stop function."""
    server = make_server(addr, port, make_wsgi_app(), _Server, handler_class=_QuietHandler)
    thread = threading.Thread(target=server.serve_forever, name="metrics", daemon=True)
    thread.start()
    log.info("metrics endpoint started", extra={"port": port})

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    return stop
