"""Prometheus metrics: what is counted, how it is labelled, where it is served,
and that the alert rules only use metrics the service exports."""

from __future__ import annotations

import re
import socket
import urllib.request
from pathlib import Path
from typing import Any

import yaml
from prometheus_client import REGISTRY

from querycraft.api import metrics
from tests.conftest import ROOT
from tests.test_api_unit import AUTH, AllowAll, AnyQuery, Broken, ask, client, thumbs

RULES = ROOT / "observability" / "grafana" / "provisioning" / "alerting"


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_metrics_are_not_served_on_the_public_port() -> None:
    c, _ = client()
    with c:
        assert c.get("/metrics").status_code == 404


def test_requests_are_counted_by_route_template_not_raw_path() -> None:
    route = "/v1/queries/{query_id}"
    before = value("querycraft_http_requests_total", route=route, method="GET", status="404")
    c, _ = client()
    with c:
        for i in range(3):
            c.get(f"/v1/queries/00000000-0000-0000-0000-00000000000{i}", headers=AUTH)
    after = value("querycraft_http_requests_total", route=route, method="GET", status="404")
    assert after - before == 3
    assert value("querycraft_http_request_duration_seconds_count", route=route) >= 3


def test_answers_cache_events_and_cost_are_counted() -> None:
    names = [
        ("querycraft_ask_total", {"status": "answered", "source": "llm"}),
        ("querycraft_ask_total", {"status": "answered", "source": "cache"}),
        ("querycraft_cache_events_total", {"event": "miss"}),
        ("querycraft_cache_events_total", {"event": "stored"}),
        ("querycraft_cache_events_total", {"event": "hit"}),
        ("querycraft_cache_events_total", {"event": "evicted"}),
        ("querycraft_llm_cost_usd_total", {}),
    ]
    before = [value(n, **lbl) for n, lbl in names]
    c, _ = client(queries=AnyQuery(), limiter=AllowAll())
    with c:
        first = ask(c).json()  # miss, llm, stored
        ask(c)  # hit
        thumbs(c, first["query_id"], -1)  # evicted
    delta = [value(n, **lbl) - b for (n, lbl), b in zip(names, before, strict=True)]
    assert delta[:6] == [1, 1, 1, 1, 1, 1]
    assert abs(delta[6] - 0.001) < 1e-9  # the fake engine's cost


def test_tolerated_redis_failures_are_counted() -> None:
    before = value("querycraft_dependency_errors_total", dependency="redis")
    c, _ = client(cache=Broken(), limiter=Broken())
    with c:
        assert ask(c).status_code == 200  # fail open...
    assert (
        value("querycraft_dependency_errors_total", dependency="redis") - before >= 2
    )  # ...loudly


class FakePools:
    def stats(self) -> dict[str, dict[str, int]]:
        return {"reader": {"pool_size": 3, "pool_available": 1, "requests_waiting": 2}}


def test_pool_gauges_are_read_at_scrape_time() -> None:
    assert value("querycraft_db_pool_size", pool="reader") == 0  # no pools: no samples
    metrics.POOLS.pools = FakePools()  # type: ignore[assignment]
    try:
        assert value("querycraft_db_pool_size", pool="reader") == 3
        assert value("querycraft_db_pool_requests_waiting", pool="reader") == 2
    finally:
        metrics.POOLS.pools = None


def test_metrics_port_serves_prometheus_text() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    stop = metrics.serve(port)
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=3).read()
    finally:
        stop()
    assert b"querycraft_http_requests_total" in body


def _rules(path: Path) -> list[dict[str, Any]]:
    return [r for g in yaml.safe_load(path.read_text())["groups"] for r in g["rules"]]


def test_alert_rules_only_use_exported_metrics() -> None:
    rules = _rules(RULES / "querycraft-api-rules.yaml")
    assert len(rules) == 6 and len({r["uid"] for r in rules}) == 6
    for rule in rules:
        expr = rule["data"][0]["model"]["expr"]
        used = set(re.findall(r"\b(querycraft_[a-z_]+|up)\b", expr))
        base = {re.sub(r"_(bucket|count|sum)$", "", m) for m in used}
        assert base <= metrics.EXPORTED | {"up"}, (rule["title"], base - metrics.EXPORTED)
        assert rule["annotations"]["runbook"] and rule["labels"]["severity"] in {
            "warning",
            "critical",
        }


def test_every_exported_metric_exists_in_the_registry() -> None:
    metrics.POOLS.pools = FakePools()  # type: ignore[assignment]
    try:
        families = {m.name for m in REGISTRY.collect()}
    finally:
        metrics.POOLS.pools = None
    # Counters are registered without their _total suffix.
    assert {n.removesuffix("_total") for n in metrics.EXPORTED} <= families


def test_contact_point_reads_the_webhook_from_the_environment() -> None:
    doc = yaml.safe_load((RULES / "contact-points.yaml").read_text())
    receiver = doc["contactPoints"][0]["receivers"][0]
    assert receiver["settings"]["url"] == "$ALERT_WEBHOOK_URL"  # never a URL in git
    assert doc["policies"][0]["receiver"] == doc["contactPoints"][0]["name"]


def test_alert_emails_come_from_the_environment() -> None:
    doc = yaml.safe_load((RULES / "contact-points.yaml").read_text())
    email = next(r for r in doc["contactPoints"][0]["receivers"] if r["type"] == "email")
    assert email["settings"]["addresses"] == "$ALERT_EMAILS"  # no real address in git
    compose = (ROOT / "observability" / "compose.yaml").read_text()
    # Grafana refuses an email receiver with no address, so the variable needs a default
    assert "ALERT_EMAILS: ${ALERT_EMAILS:-" in compose
