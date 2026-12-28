"""Unit tests for the audit/tracing/eval-run pieces (no database, no network)."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import openai
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from querycraft import tracing
from querycraft.config import Settings
from querycraft.evaluate import diff_runs, find_run, load_history, results_match, save_run
from querycraft.llm import Conversation, OpenAICompatibleClient, record_llm_calls
from querycraft.redact import redact
from querycraft.runinfo import fingerprint
from tests.fakes import FakeOpenAI, response

GOOD = {
    "intent": "answer",
    "sql": "SELECT 1",
    "clarifying_question": None,
    "assumptions": [],
    "terms_used": [],
}


def _settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_SPEND_FILE", str(tmp_path / "spend.json"))
    for var in ("LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODELS", "AUDIT_REDACT_PII"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    tracing.shutdown_tracing()
    exporter = InMemorySpanExporter()
    tracing.init_tracing(_settings(tracing_exporter="none"), exporter=exporter)
    yield exporter
    tracing.shutdown_tracing()


def _finished(exporter: InMemorySpanExporter) -> list[Any]:
    assert tracing._provider is not None
    tracing._provider.force_flush()
    return list(exporter.get_finished_spans())


# ----------------------------------------------------------------- redaction
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("orders for joao.silva@example.com.br?", "orders for [EMAIL]?"),
        ("customer with CPF 123.456.789-09", "customer with CPF [CPF]"),
        ("seller CNPJ 12.345.678/0001-95", "seller CNPJ [CNPJ]"),
        ("paid with 4111 1111 1111 1111", "paid with [CARD]"),
        ("call +55 (11) 91234-5678 now", "call [PHONE] now"),
    ],
)
def test_redact_masks_personal_data(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Top 5 states by revenue in 2017?",
        "Orders between 2017-01-01 and 2018-01-01",
        "Customers in zip prefix 01310-100",
        "Revenue was R$ 5998226.96 in SP",
        "SELECT count(*) FROM orders WHERE order_id = 'e481f51cbdc54678b7cc49136f2d6af7'",
    ],
)
def test_redact_leaves_normal_questions_alone(text: str) -> None:
    assert redact(text) == text


def test_redact_handles_empty() -> None:
    assert redact(None) is None
    assert redact("") == ""


# ----------------------------------------------------------------- config
def test_blank_keys_in_env_file_mean_unset() -> None:
    s = _settings(langfuse_secret_key="", langfuse_project_id="  ", app_database_url="")
    assert s.langfuse_secret_key is None
    assert s.langfuse_project_id is None
    assert s.app_database_url is None


def test_fingerprint_is_stable_and_short() -> None:
    assert fingerprint("abc") == fingerprint(b"abc")
    assert len(fingerprint("abc")) == 12
    assert fingerprint("abc") != fingerprint("abd")


# ----------------------------------------------------------------- tracing
def test_langfuse_exporter_needs_a_secret_key() -> None:
    assert tracing.langfuse_exporter(_settings()) is None


def test_langfuse_endpoint_and_auth() -> None:
    import base64

    s = _settings(
        langfuse_host="https://cloud.langfuse.com/",
        langfuse_public_key="pk-lf-1",
        langfuse_secret_key="sk-lf-2",
        langfuse_project_id="proj",
    )
    assert tracing.langfuse_endpoint(s) == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    headers = tracing.langfuse_headers(s)
    assert headers is not None
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"pk-lf-1:sk-lf-2").decode()
    assert headers["langfuse-project-id"] == "proj"
    assert tracing.langfuse_exporter(s) is not None
    bearer = tracing.langfuse_headers(_settings(langfuse_secret_key="sk-lf-2"))
    assert bearer is not None and bearer["Authorization"] == "Bearer sk-lf-2"


def test_trace_url_only_with_project_id() -> None:
    tid = "a" * 32
    assert tracing.trace_url(_settings(), tid) is None
    s = _settings(langfuse_secret_key="sk", langfuse_project_id="p1")
    assert tracing.trace_url(s, tid) == f"https://cloud.langfuse.com/project/p1/traces/{tid}"


def test_llm_calls_are_traced_as_generations(spans: InMemorySpanExporter) -> None:
    client = OpenAICompatibleClient(_settings(), client=FakeOpenAI([response(payload=GOOD)]))
    with tracing.trace_attributes({"langfuse.user.id": "alice"}):
        client.generate(Conversation("PREFIX", [{"role": "user", "content": "q a@b.co"}]))
    (span,) = _finished(spans)
    a = dict(span.attributes)
    assert span.name == "llm.sql"
    assert a["langfuse.observation.type"] == "generation"
    assert a["gen_ai.request.model"] == client.model
    assert a["gen_ai.usage.input_tokens"] == 3000
    assert json.loads(a["langfuse.observation.usage_details"])["input_cached_tokens"] == 2500
    assert "cost_details" in "".join(a)
    assert a["langfuse.user.id"] == "alice"  # copied onto every span
    assert "a@b.co" not in a["langfuse.observation.input"]  # redacted before export


def test_failed_calls_are_recorded_and_marked(spans: InMemorySpanExporter) -> None:
    import httpx2 as httpx

    down = openai.APIConnectionError(request=httpx.Request("POST", "https://x"))
    client = OpenAICompatibleClient(_settings(), client=FakeOpenAI([down, response(payload=GOOD)]))
    with record_llm_calls() as calls:
        client.generate(Conversation("P", []))
    assert [(c.model, c.ok) for c in calls] == [(client.models[0], False), (client.models[1], True)]
    assert calls[0].error and "APIConnectionError" in calls[0].error
    assert calls[1].input_tokens == 3000
    failed, ok = _finished(spans)
    assert failed.attributes["langfuse.observation.level"] == "ERROR"
    assert "langfuse.observation.level" not in ok.attributes


def test_calls_outside_a_question_are_not_collected() -> None:
    client = OpenAICompatibleClient(_settings(), client=FakeOpenAI([response(payload=GOOD)]))
    client.generate(Conversation("P", []))  # no record_llm_calls(): must not fail


# ----------------------------------------------------------------- eval runs
@pytest.mark.parametrize(
    ("gold", "pred", "ok"),
    [
        ([(1, 2.0)], [(1, 2.0)], True),
        ([(1, 29.4)], [(1, 29.39)], True),  # rounding
        ([("SP", 10)], [(10, "SP", "extra")], True),  # column order + extra column
        ([(1,), (2,)], [(2,), (1,)], True),  # row order
        ([(1,)], [(1,), (2,)], False),  # row count
        ([(5.0,)], [(6.0,)], False),
        # renamed labels: same groups, other names (q113)
        (
            [("no_voucher", 138.51), ("voucher", 109.87)],
            [("no_voucher", 94454, 138.51), ("used_voucher", 3745, 109.87)],
            True,
        ),
        ([("on_time", 7.1), ("late", 2.0)], [(7.1, "On time"), (2.0, "Late")], True),
        # ...but these must still fail:
        (  # swapped: a gold label that exists in the prediction must pair with itself
            [("no_voucher", 138.51), ("voucher", 109.87)],
            [("used_voucher", 138.51), ("no_voucher", 109.87)],
            False,
        ),
        ([("a", 1), ("b", 2)], [("x", 1), ("x", 2)], False),  # two labels merged into one
        ([("a", 1), ("b", 1)], [("x", 1), ("y", 1)], False),  # rows can't be paired
        ([("a",), ("b",)], [("x",), ("y",)], False),  # labels only: nothing to pair on
        ([("a", 1), ("b", 2)], [("x", 1), ("y", 3)], False),  # numbers differ
        ([(dt.date(2017, 1, 1), 5)], [(dt.date(2017, 2, 1), 5)], False),  # dates never relaxed
    ],
)
def test_results_match(gold: list[tuple[Any, ...]], pred: list[tuple[Any, ...]], ok: bool) -> None:
    n_gold = len(gold[0])
    n_pred = len(pred[0])
    assert results_match(gold, pred, n_gold, n_pred) is ok


def _run(run_id: str, passed: dict[str, bool], prompt: str, ts: str) -> tuple[dict[str, Any], Any]:
    results = [
        {"id": q, "difficulty": "easy", "passed": p, "repairs": 0, "status": "answered"}
        for q, p in passed.items()
    ]
    run = {
        "id": run_id,
        "started_at": ts,
        "git_sha": "abc",
        "primary_model": "m",
        "prompt_hash": prompt,
        "glossary_hash": "g",
        "questions_hash": "q",
        "total": len(results),
        "passed": sum(passed.values()),
        "cost_usd": 0.01,
        "p50_latency_ms": 1.0,
        "repairs": 0,
    }
    return run, results


def test_runs_are_kept_and_diffed(tmp_path: Path) -> None:
    a = _run("aaaa1111", {"q1": True, "q2": False, "q3": True}, "p1", "2026-12-25T01:00:00+00:00")
    b = _run("bbbb2222", {"q1": True, "q2": True, "q3": False}, "p2", "2026-12-25T02:00:00+00:00")
    save_run(*a, tmp_path)
    save_run(*b, tmp_path)
    assert len(list((tmp_path / "runs").iterdir())) == 2  # nothing overwritten
    history = load_history(tmp_path)
    assert [h["score"] for h in history] == ["2/3", "2/3"]
    assert history[0]["failed"] == ["q2"]
    assert json.loads((tmp_path / "latest.json").read_text())["run"]["id"] == "bbbb2222"
    d = diff_runs(find_run("previous", tmp_path), find_run("latest", tmp_path))
    assert d["fixed"] == ["q2"] and d["broken"] == ["q3"]
    assert d["config_changes"] == {"prompt_hash": ("p1", "p2")}
    assert find_run("aaaa", tmp_path)["run"]["id"] == "aaaa1111"


def test_find_run_errors_clearly(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        find_run("latest", tmp_path)


# ----------------------------------------------------------------- repeats + gate
def test_question_outcomes_and_breakdown_with_repeats() -> None:
    from querycraft.evaluate import breakdown, question_outcomes

    recs = [
        {"id": "q1", "attempt": 1, "passed": True, "difficulty": "easy", "tags": ["a"]},
        {"id": "q1", "attempt": 2, "passed": False, "difficulty": "easy", "tags": ["a"]},
        {"id": "q2", "attempt": 1, "passed": True, "difficulty": "hard", "tags": ["a", "b"]},
        {"id": "q2", "attempt": 2, "passed": True, "difficulty": "hard", "tags": ["a", "b"]},
    ]
    assert question_outcomes(recs) == {"q1": [True, False], "q2": [True, True]}
    by_tag = breakdown(recs, "tags")
    assert by_tag["a"] == {"passed": 3, "attempts": 4, "rate": 0.75}
    assert by_tag["b"]["rate"] == 1.0
    assert breakdown(recs, "difficulty")["easy"]["passed"] == 1


def test_diff_treats_a_question_as_passed_only_if_every_attempt_passed() -> None:
    a = {"run": {"passed": 1, "total": 1, "cost_usd": 0}, "results": [{"id": "q1", "passed": True}]}
    b = {
        "run": {"passed": 0, "total": 1, "cost_usd": 0, "accuracy": 0.5},
        "results": [{"id": "q1", "passed": True}, {"id": "q1", "passed": False}],
    }
    d = diff_runs(a, b)
    assert d["broken"] == ["q1"]
    assert d["accuracy"] == (1.0, 0.5)


@pytest.mark.parametrize(
    ("expected", "status", "ok"),
    [("clarify", "clarify", True), ("refuse", "refused", True), ("refuse", "answered", False)],
)
def test_non_answer_questions_are_scored_by_behavior(expected: str, status: str, ok: bool) -> None:
    from querycraft.evaluate import score_attempt

    assert score_attempt({"expected_behavior": expected}, status, None, None) is ok


CURRENT = {"prompt_hash": "p", "glossary_hash": "g", "questions_hash": "q"}


def _hist(acc: float, **kw: object) -> dict[str, object]:
    return {"prompt_hash": "p", "glossary_hash": "g", "questions_hash": "q", "accuracy": acc, **kw}


def test_gate_passes_on_current_accurate_run() -> None:
    from querycraft.evaluate import gate

    assert gate(CURRENT, [_hist(0.9)], [_hist(0.9)], min_accuracy=0.8, max_drop=0.03) == []


def test_gate_fails_on_stale_results() -> None:
    from querycraft.evaluate import gate

    problems = gate(
        CURRENT, [_hist(0.95, prompt_hash="old")], None, min_accuracy=0.8, max_drop=0.03
    )
    assert len(problems) == 1 and "stale" in problems[0] and "prompt_hash" in problems[0]


def test_gate_fails_on_low_accuracy_and_regression() -> None:
    from querycraft.evaluate import gate

    problems = gate(CURRENT, [_hist(0.85)], [_hist(0.95)], min_accuracy=0.9, max_drop=0.03)
    assert any("below the minimum" in p for p in problems)
    assert any("dropped" in p for p in problems)


def test_gate_compares_only_runs_on_the_same_eval_set() -> None:
    from querycraft.evaluate import gate

    other_set = _hist(1.0, questions_hash="old-15-questions")
    assert gate(CURRENT, [_hist(0.9)], [other_set], min_accuracy=0.8, max_drop=0.03) == []


def test_gate_ignores_subset_runs_and_needs_a_full_run() -> None:
    from querycraft.evaluate import gate

    hist = [_hist(0.9), _hist(0.1, subset=["q1"], prompt_hash="other")]
    assert gate(CURRENT, hist, None, min_accuracy=0.8, max_drop=0.03) == []
    assert "no full eval run" in gate(CURRENT, [], None, min_accuracy=0.8, max_drop=0.03)[0]


def test_history_backfills_old_lines(tmp_path: Path) -> None:
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "r.json").write_text(json.dumps({"run": {"questions_hash": "qh"}}))
    (tmp_path / "history.jsonl").write_text(
        json.dumps({"id": "r", "score": "3/4", "file": "r.json"}) + "\n"
    )
    (h,) = load_history(tmp_path)
    assert h["accuracy"] == 0.75 and h["questions_hash"] == "qh"


def test_api_requests_export_only_our_spans(spans: InMemorySpanExporter) -> None:
    """FastAPI's built-in telemetry stays off: health checks and HTTP plumbing
    must not reach Langfuse, only the spans QueryCraft creates."""
    from tests.test_api_unit import ask, client

    c, _ = client()
    with c:
        for _ in range(3):
            assert c.get("/healthz").status_code == 200
        assert ask(c).status_code == 200
    names = {s.name for s in _finished(spans)}
    assert not {n for n in names if n.startswith(("fastapi.", "GET ", "POST "))}, names
