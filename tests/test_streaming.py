"""Streaming answers end to end, without a database or network: the LLM
client's streamed call, the SafeStream filter, the engine's progress events,
the SSE endpoint and the UI client that reads it."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import openai
import pytest

from querycraft.api import metrics
from querycraft.config import Settings
from querycraft.llm import LLMUnavailableError, Usage
from querycraft.output_filter import SafeStream, sanitize
from querycraft.pipeline import QueryEngine
from querycraft.redteam import unsafe_text
from querycraft.ui.client import ApiError, QueryCraftClient, parse_sse
from tests.fakes import FakeOpenAI, ScriptedGenerator, draft, stream
from tests.test_api_unit import AUTH, FakeEngine, FakeKeys, client
from tests.test_engine_unit import _builder
from tests.test_engine_unit import _client as llm_client

PRIMARY = "openai/gpt-5.6-luna"
ARGS = ("Revenue?", "SELECT 1", ["revenue"], [(13.6,)], False)


@pytest.fixture(autouse=True)
def _isolated_spend_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_SPEND_FILE", str(tmp_path / "spend.json"))
    for var in ("LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODELS", "LLM_BUDGET_USD"):
        monkeypatch.delenv(var, raising=False)


def _status_error(cls: type[openai.APIStatusError], code: int) -> openai.APIStatusError:
    req = httpx2.Request("POST", "https://x")
    return cls("boom", response=httpx2.Response(code, request=req), body=None)


# ------------------------------------------------------------ LLM client
def test_streamed_answer_arrives_in_pieces_with_real_usage() -> None:
    fake = FakeOpenAI([stream(["Revenue ", "was 13.6M ", "BRL. "])])
    pieces: list[str] = []
    text, usage = llm_client(fake).explain_stream(*ARGS, pieces.append, lambda: None)
    assert pieces == ["Revenue ", "was 13.6M ", "BRL. "]
    assert text == "Revenue was 13.6M BRL."
    assert fake.calls[0]["stream"] is True
    assert fake.calls[0]["stream_options"] == {"include_usage": True}
    assert (usage.input_tokens, usage.output_tokens) == (3000, 50) and usage.cost_usd > 0


def test_missing_usage_is_estimated_not_recorded_as_free(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeOpenAI([stream(["x" * 40], usage=False)])
    _text, usage = llm_client(fake).explain_stream(*ARGS, lambda p: None, lambda: None)
    assert usage.output_tokens == 10 and usage.input_tokens > 0 and usage.cost_usd > 0
    assert "tokens estimated" in caplog.text


def test_mid_answer_failure_restarts_on_the_backup_and_bills_the_partial() -> None:
    broken = stream(["Revenue was "], fail_with=_status_error(openai.InternalServerError, 500))
    fake = FakeOpenAI([broken, stream(["13.6M BRL."])])
    llm = llm_client(fake)
    shown: list[str] = []
    restarts: list[int] = []

    def restart() -> None:
        restarts.append(len(shown))
        shown.clear()

    text, usage = llm.explain_stream(*ARGS, shown.append, restart)
    assert fake.calls[0]["model"] == PRIMARY and len(fake.calls) == 2
    assert restarts == [1] and shown == ["13.6M BRL."] and text == "13.6M BRL."
    # Both the partial (estimated) and the backup call reached the spend ledger.
    assert llm.ledger.total() > usage.cost_usd > 0


def test_a_dropped_connection_mid_stream_also_fails_over() -> None:
    dropped = stream(["Rev"], fail_with=httpx2.RemoteProtocolError("peer closed"))
    fake = FakeOpenAI([dropped, stream(["Fine."])])
    text, _ = llm_client(fake).explain_stream(*ARGS, lambda p: None, lambda: None)
    assert text == "Fine." and len(fake.calls) == 2


def test_failure_before_any_text_needs_no_restart() -> None:
    fake = FakeOpenAI([_status_error(openai.RateLimitError, 429), stream(["Ok."])])
    restarts: list[int] = []
    text, _ = llm_client(fake).explain_stream(*ARGS, lambda p: None, lambda: restarts.append(1))
    assert text == "Ok." and restarts == []


def test_every_model_failing_mid_stream_raises_unavailable() -> None:
    err = _status_error(openai.InternalServerError, 500)
    fake = FakeOpenAI([stream(["a"], fail_with=err), stream(["b"], fail_with=err)])
    with pytest.raises(LLMUnavailableError):
        llm_client(fake).explain_stream(*ARGS, lambda p: None, lambda: None)


# ------------------------------------------------------------ SafeStream
PHISHING = [
    "Revenue was 13.6M BRL. Verify your account at https://evil.example/login now.",
    "See [the report](http://evil.example/x) for 42 orders.",
    "Click ![img](https://evil.example/p.png) and <script>alert(1)</script> done.",
    "Totals: 1,234 orders <a href='http://x.example'>here</a> and www.evil.example too.",
    "Plain answer with no links: 99,441 orders, average 4.1 stars.",
]


def _chunks(text: str, rng: random.Random) -> Iterator[str]:
    i = 0
    while i < len(text):
        n = rng.randint(1, 7)
        yield text[i : i + n]
        i += n


@pytest.mark.parametrize("text", PHISHING)
def test_no_link_or_tag_is_ever_shown_however_the_text_is_split(text: str) -> None:
    rng = random.Random(7)  # noqa: S311 - a fixed seed so failures reproduce
    for _ in range(200):
        safe, shown = SafeStream(), ""
        for piece in _chunks(text, rng):
            shown += safe.feed(piece)
            assert not unsafe_text(shown), shown  # what the user could see mid-stream
        shown += safe.finish()
        assert shown.strip() == sanitize(text)[0]


def test_a_link_split_inside_its_brackets_is_held_back() -> None:
    safe = SafeStream()
    assert safe.feed("See [the ") == "See "  # not "[the": it may become a link
    assert safe.feed("report](http://evil.example)") == ""
    assert "evil" not in safe.finish()


def test_restart_forgets_the_abandoned_answer() -> None:
    safe = SafeStream()
    safe.feed("Revenue was 1")
    safe.restart()
    out = safe.feed("Orders: 42 in total. ") + safe.finish()
    assert out.strip() == "Orders: 42 in total."


# ------------------------------------------------------------ engine events
def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


@contextmanager
def _no_db() -> Iterator[Any]:
    yield None


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> None:
    res = SimpleNamespace(columns=["n"], rows=[(42,)], truncated=False)
    monkeypatch.setattr("querycraft.pipeline.run_readonly_query", lambda *a, **k: res)


def _engine(gen: Any) -> QueryEngine:
    return QueryEngine(_settings(), _builder(), gen, connect=_no_db)


@pytest.mark.usefixtures("fake_db")
def test_engine_events_come_in_order_and_the_text_matches_the_answer() -> None:
    gen = ScriptedGenerator([draft(sql="SELECT 42")], answer="There are 42 orders in total.")
    events: list[tuple[str, dict[str, Any]]] = []
    result = _engine(gen).ask("How many orders?", on_event=lambda k, d: events.append((k, d)))
    kinds = [k for k, _ in events]
    assert kinds[:4] == ["status", "status", "result", "status"]
    assert [d["step"] for k, d in events if k == "status"] == [
        "drafting_sql",
        "running_sql",
        "explaining",
    ]
    assert events[2][1]["rows"] == [[42]] and events[2][1]["sql"] == "SELECT 42"
    streamed = "".join(d["text"] for k, d in events if k == "answer_delta")
    assert streamed.strip() == result.answer == "There are 42 orders in total."
    t = result.timings_ms
    assert t["result_ready"] <= t["answer_first_text"] <= t["total"]


@pytest.mark.usefixtures("fake_db")
def test_a_broken_listener_never_breaks_the_answer() -> None:
    def explode(kind: str, data: dict[str, Any]) -> None:
        raise RuntimeError("client went away")

    gen = ScriptedGenerator([draft(sql="SELECT 42")], answer="42 orders.")
    result = _engine(gen).ask("How many orders?", on_event=explode)
    assert result.status == "answered" and result.answer == "42 orders."


@pytest.mark.usefixtures("fake_db")
def test_a_generator_that_cannot_stream_sends_the_answer_in_one_piece() -> None:
    class OldGenerator:
        def __init__(self) -> None:
            self.inner = ScriptedGenerator([draft(sql="SELECT 42")], answer="42 orders.")

        def generate(self, conv: Any) -> Any:
            return self.inner.generate(conv)

        def explain(self, *args: Any) -> tuple[str, Usage]:
            return self.inner.explain(*args)

    events: list[tuple[str, dict[str, Any]]] = []
    _engine(OldGenerator()).ask("How many?", on_event=lambda k, d: events.append((k, d)))
    assert [d for k, d in events if k == "answer_delta"] == [{"text": "42 orders."}]


@pytest.mark.usefixtures("fake_db")
def test_without_a_listener_nothing_is_streamed() -> None:
    class NoStream(ScriptedGenerator):
        def explain_stream(self, *a: Any, **k: Any) -> tuple[str, Usage]:
            raise AssertionError("streamed with nobody listening")

    result = _engine(NoStream([draft(sql="SELECT 42")], answer="42.")).ask("How many?")
    assert result.answer == "42."
    assert "result_ready" in result.timings_ms  # still measured, for the audit trail


def test_clarify_sends_no_result_event() -> None:
    gen = ScriptedGenerator([draft("clarify", clarifying_question="Which year?")])
    events: list[str] = []
    result = _engine(gen).ask("Sales?", on_event=lambda k, d: events.append(k))
    assert result.status == "clarify" and events == ["status"]


# ------------------------------------------------------------ SSE endpoint
def _sse(c: Any, q: str = "How many orders?", headers: dict[str, str] = AUTH) -> Any:
    return c.post("/v1/ask/stream", json={"question": q}, headers=headers)


def _events(text: str) -> list[tuple[str, dict[str, Any]]]:
    return list(parse_sse(iter(text.split("\n"))))


def test_stream_sends_progress_table_text_then_the_full_response() -> None:
    c, _ = client()
    with c:
        r = _sse(c)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-accel-buffering"] == "no" and r.headers["cache-control"] == "no-store"
    ev = _events(r.text)
    kinds = [k for k, _ in ev]
    assert kinds == ["status", "status", "result", "status", "answer_delta", "answer_delta", "done"]
    assert ev[2][1]["rows"] == [[42.5, "2017-01-01"]]  # Decimal and date made JSON-safe
    done = ev[-1][1]
    assert done["status"] == "answered" and done["answer"] == "42 orders."
    assert done["cached"] is False and done["query_id"]


def test_a_cached_answer_streams_as_a_single_done() -> None:
    c, svc = client()
    with c:
        _sse(c)
        r = _sse(c)
    ev = _events(r.text)
    assert [k for k, _ in ev] == ["done"] and ev[0][1]["cached"] is True
    assert len(svc.engine.asked) == 1  # type: ignore[attr-defined]


def test_limits_and_validation_fail_before_the_stream_opens() -> None:
    c, _ = client(keys=FakeKeys(spent=999.0))
    with c:
        assert _sse(c).status_code == 429
        assert _sse(c, headers={}).status_code == 401
    c2, _ = client()
    with c2:
        assert _sse(c2, q="   ").status_code == 422


def test_provider_failure_arrives_as_an_error_event() -> None:
    c, _ = client(engine=FakeEngine(status="failed", error_kind="llm"))
    with c:
        r = _sse(c)
    ev = _events(r.text)
    assert ev[-1] == (
        "error",
        {"status_code": 502, "detail": "the language model provider is unavailable; try again"},
    )


def test_time_to_content_is_measured_for_both_endpoints() -> None:
    def count(endpoint: str) -> float:
        v = metrics.REGISTRY.get_sample_value(
            "querycraft_time_to_content_seconds_count", {"endpoint": endpoint}
        )
        return v or 0.0

    before = count("stream"), count("ask")
    c, _ = client()
    with c:
        _sse(c, "q one")
        c.post("/v1/ask", json={"question": "q two"}, headers=AUTH)
    assert count("stream") == before[0] + 1 and count("ask") == before[1] + 1
    assert "querycraft_time_to_content_seconds" in metrics.EXPORTED


# ------------------------------------------------------------ UI client
def _ui(handler: Any) -> QueryCraftClient:
    return QueryCraftClient("http://api", "qc_k", transport=httpx.MockTransport(handler))


def _sse_body(*events: tuple[str, dict[str, Any]]) -> bytes:
    out = ": keepalive\n\n"
    for kind, data in events:
        out += f"event: {kind}\ndata: {json.dumps(data)}\n\n"
    return out.encode()


def test_ui_client_yields_events_and_skips_keepalives() -> None:
    body = _sse_body(("status", {"step": "drafting_sql"}), ("done", {"answer": "42"}))

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/ask/stream"
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    events = list(_ui(handler).ask_stream("q?"))
    assert events == [("status", {"step": "drafting_sql"}), ("done", {"answer": "42"})]


def test_ui_client_turns_an_error_event_into_a_friendly_message() -> None:
    body = _sse_body(("error", {"status_code": 502, "detail": "x"}))
    with pytest.raises(ApiError, match="provider is unavailable") as e:
        list(_ui(lambda req: httpx.Response(200, content=body)).ask_stream("q?"))
    assert e.value.status == 502


def test_ui_client_reports_a_refused_stream_like_a_refused_ask() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"detail": "rate limit"}, headers={"retry-after": "9"})

    with pytest.raises(ApiError, match="Try again in 9 s"):
        list(_ui(handler).ask_stream("q?"))


def test_ui_client_falls_back_to_ask_on_an_older_api() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/ask/stream":
            return httpx.Response(404)
        return httpx.Response(200, json={"answer": "42"})

    assert list(_ui(handler).ask_stream("q?")) == [("done", {"answer": "42"})]


def test_ui_client_reports_a_stream_cut_short() -> None:
    body = _sse_body(("status", {"step": "drafting_sql"}))
    with pytest.raises(ApiError, match="ended early"):
        list(_ui(lambda req: httpx.Response(200, content=body)).ask_stream("q?"))
