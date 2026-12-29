"""LLM integration: turn a prompt into a validated SqlDraft, and results into
a short answer. Provider-neutral.

One client speaks the OpenAI chat-completions protocol, which OpenRouter,
Gemini, Mistral and Ollama also expose, so switching provider is a config
change (LLM_PROVIDER), not a code change. The rest of the system depends only
on the SqlGenerator protocol.

Failover: the client holds an ordered list of models (primary + backups). If a
model is unavailable (connection error, timeout, 429, 5xx, model not found) or
returns unusable output, the next one is tried, and an unavailable model is
skipped for LLM_COOLDOWN_S seconds (a minimal circuit breaker). Refusals,
truncation, auth errors and the budget guard do NOT fail over: another model
would not fix them.

Design points:
* Structured output: response_format = strict JSON schema. Some providers
  enforce schemas loosely, so the reply is ALWAYS re-validated with pydantic
  and retried once if it doesn't match.
* Prompt layout keeps the stable prefix first, so providers with automatic
  prefix caching (OpenAI, Gemini) can reuse it.
* Spending guard: every call is priced and recorded in a ledger (a JSON file for
  one process, or billing.llm_spend in Postgres, shared by every process);
  calls are refused once the budget is reached.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Protocol, TypeVar

import httpx2  # the HTTP library the openai SDK is built on (not httpx)
import openai
from pydantic import BaseModel, ConfigDict, ValidationError

from querycraft import tracing
from querycraft.config import ConfigError, Settings
from querycraft.pools import Connector, direct
from querycraft.redact import redact

log = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass(frozen=True)
class Provider:
    base_url: str | None  # None = the OpenAI SDK default
    default_model: str
    token_param: str  # name of the max-output-tokens parameter
    needs_key: bool = True
    default_fallbacks: tuple[str, ...] = ()
    reports_cost: bool = False  # response.usage.cost holds the billed USD


# Model names and prices change often: check the provider's console and
# override with LLM_MODEL / LLM_PRICE_INPUT / LLM_PRICE_OUTPUT as needed.
PROVIDERS: dict[str, Provider] = {
    # One key, many vendors. Primary and backup come from different companies,
    # so one vendor's outage can't take both down.
    "openrouter": Provider(
        "https://openrouter.ai/api/v1",
        "openai/gpt-5.6-luna",
        "max_tokens",
        default_fallbacks=("mistralai/mistral-small-2603",),
        reports_cost=True,
    ),
    "gemini": Provider(
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "gemini-3.8-flash",
        "max_tokens",
    ),
    "openai": Provider(None, "gpt-5.4-nano", "max_completion_tokens"),
    "mistral": Provider("https://api.mistral.ai/v1", "mistral-small-latest", "max_tokens"),
    "ollama": Provider(
        "http://localhost:11434/v1", "qwen2.5-coder:7b", "max_tokens", needs_key=False
    ),
}

# USD per million tokens: (input, output, cached input). Paid-tier list prices
# as of December 2026, approximate. A free tier (Gemini) or local model costs
# $0 in reality; the ledger then over-estimates, which is the safe direction.
PRICES: dict[str, tuple[float, float, float]] = {
    # OpenRouter list prices (openrouter.ai/api/v1/models, 2026-12-24). Only a
    # backup: OpenRouter reports the billed cost of each call itself.
    "openai/gpt-5.6-luna": (0.20, 1.20, 0.02),
    "mistralai/mistral-small-2603": (0.15, 0.60, 0.015),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gpt-5.4-nano": (0.20, 1.25, 0.02),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    "gpt-4.1-nano": (0.10, 0.40, 0.025),
    "mistral-small-latest": (0.15, 0.60, 0.15),
}
LOCAL_PROVIDERS = {"ollama"}
# Used only if a cost-reporting provider omits the cost for a model we have no
# price for: deliberately high, so the ledger over-counts rather than under-counts.
CONSERVATIVE_PRICE = (10.0, 40.0, 10.0)


class SqlDraft(BaseModel):
    """What the model must return for every question."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal["answer", "clarify", "refuse"]
    sql: str | None
    clarifying_question: str | None
    assumptions: list[str]
    terms_used: list[str]


def _strip_titles(node: Any) -> Any:
    """Remove pydantic's cosmetic 'title' keys; some strict-schema validators reject them."""
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


SQL_DRAFT_SCHEMA: dict[str, Any] = _strip_titles(SqlDraft.model_json_schema())


class LLMError(RuntimeError):
    """The model call failed or returned no usable output."""


class LLMUnavailableError(LLMError):
    """Network, rate limit or server error after the SDK's own retries."""


class LLMModelNotFoundError(LLMUnavailableError):
    """The provider doesn't serve this model (renamed, retired, typo)."""


class LLMOutputError(LLMError):
    """The model's output didn't match the SqlDraft schema, even after a retry."""


class LLMRefusalError(LLMError):
    """The model declined the request."""


class BudgetExceededError(LLMError):
    """The recorded LLM spend has reached LLM_BUDGET_USD."""


class BudgetCheckUnavailableError(BudgetExceededError):
    """The spend total couldn't be read. Treated like an exhausted budget (no
    call is made): spending money without knowing the total is the wrong
    direction to fail."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    models: list[str] = field(default_factory=list)  # which models served the calls

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.calls += other.calls
        self.cost_usd = round(self.cost_usd + other.cost_usd, 9)
        self.latency_ms = round(self.latency_ms + other.latency_ms, 1)
        self.models += [m for m in other.models if m not in self.models]


@dataclass
class LLMCall:
    """One HTTP call to a model, successful or not (stored in audit.llm_calls)."""

    kind: str  # "sql" (draft / repair) or "answer"
    model: str
    ok: bool
    started_at: datetime
    error: str | None = None
    finish_reason: str | None = None
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0


_call_log: ContextVar[list[LLMCall] | None] = ContextVar("querycraft_llm_calls", default=None)


@contextmanager
def record_llm_calls() -> Iterator[list[LLMCall]]:
    """Collect every LLM call made inside this block (one question)."""
    calls: list[LLMCall] = []
    token = _call_log.set(calls)
    try:
        yield calls
    finally:
        _call_log.reset(token)


def _log_call(call: LLMCall) -> None:
    calls = _call_log.get()
    if calls is not None:
        calls.append(call)


def price_for(settings: Settings, model: str) -> tuple[float, float, float]:
    if settings.llm_provider in LOCAL_PROVIDERS:
        return (0.0, 0.0, 0.0)
    if settings.llm_price_input is not None and settings.llm_price_output is not None:
        return (settings.llm_price_input, settings.llm_price_output, settings.llm_price_input)
    if model in PRICES:
        return PRICES[model]
    if PROVIDERS[settings.llm_provider].reports_cost:
        return CONSERVATIVE_PRICE
    raise ConfigError(
        f"no price known for model '{model}': set LLM_PRICE_INPUT and LLM_PRICE_OUTPUT "
        "(USD per million tokens) so the budget guard can work"
    )


def usage_from_response(
    prices: tuple[float, float, float], raw: Any, latency_ms: float, model: str = ""
) -> Usage:
    u = raw.usage
    inp = int(getattr(u, "prompt_tokens", 0) or 0)
    out = int(getattr(u, "completion_tokens", 0) or 0)
    details = getattr(u, "prompt_tokens_details", None)
    cached = int(getattr(details, "cached_tokens", 0) or 0)
    reported = getattr(u, "cost", None)  # OpenRouter: the USD actually billed
    if isinstance(reported, int | float) and not isinstance(reported, bool):
        cost = float(reported)
    else:
        p_in, p_out, p_cached = prices
        cost = ((inp - cached) * p_in + cached * p_cached + out * p_out) / 1_000_000
    models = [model] if model else []
    return Usage(inp, out, cached, 0, 1, round(cost, 9), round(latency_ms, 1), models)


_LEDGER_LOCK = threading.Lock()


class Ledger(Protocol):
    def total(self) -> float: ...
    def check(self) -> None: ...
    def record(self, model: str, usage: Usage) -> None: ...


class SpendLedger:
    """Running total of LLM spend, persisted to a small JSON file.

    Good enough for one process on one machine (LLM_SPEND_STORE=file). Several
    processes or API instances use PostgresSpendLedger, so they share one total.
    """

    def __init__(self, path: Path, budget_usd: float) -> None:
        self.path = path
        self.budget_usd = budget_usd

    def total(self) -> float:
        if not self.path.exists():
            return 0.0
        return float(json.loads(self.path.read_text()).get("total_usd", 0.0))

    def check(self) -> None:
        spent = self.total()
        if spent >= self.budget_usd:
            raise BudgetExceededError(
                f"LLM budget reached: ${spent:.4f} spent of ${self.budget_usd:.2f} "
                f"(raise LLM_BUDGET_USD or reset {self.path})"
            )

    def record(self, model: str, usage: Usage) -> None:
        # One lock per process: parallel eval workers share the ledger file, and
        # an unlocked read-modify-write would lose increments.
        with _LEDGER_LOCK:
            self._record(model, usage)

    def _record(self, model: str, usage: Usage) -> None:
        data: dict[str, Any] = json.loads(self.path.read_text()) if self.path.exists() else {}
        data["total_usd"] = round(float(data.get("total_usd", 0.0)) + usage.cost_usd, 9)
        data["calls"] = int(data.get("calls", 0)) + usage.calls
        by_model: dict[str, float] = data.setdefault("by_model", {})
        by_model[model] = round(by_model.get(model, 0.0) + usage.cost_usd, 9)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)  # atomic: never leaves a half-written ledger


class PostgresSpendLedger:
    """Spend shared by every process: one appended row per LLM call in
    billing.llm_spend (migration 004), total = SUM.

    * check(): fails closed. If the total can't be read, no call is made
      (BudgetCheckUnavailableError, which the API maps to 503).
    * record(): the money is already spent, so a failed insert must not hide
      the answer. It is logged as an error with the amount; the call's cost is
      also in audit.llm_calls.
    * Concurrency: calls that pass check() at the same moment can each go
      ahead, so the budget can be overshot by at most (calls in flight) x
      (the cost of one call, capped by LLM_MAX_TOKENS): cents, not dollars.
      A hard cap would reserve the worst-case cost before each call; not worth
      it at this scale (docs/ARCHITECTURE.md, ADR 22).
    """

    def __init__(self, connector: Connector, budget_usd: float) -> None:
        self.connect = connector
        self.budget_usd = budget_usd

    def total(self) -> float:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM billing.llm_spend"
            ).fetchone()
        return float(row[0]) if row else 0.0

    def check(self) -> None:
        try:
            spent = self.total()
        except Exception as e:
            log.error("spend check failed", extra={"error": f"{type(e).__name__}: {e}"})
            raise BudgetCheckUnavailableError(
                "LLM budget check unavailable (spend ledger unreachable); no call made"
            ) from e
        if spent >= self.budget_usd:
            raise BudgetExceededError(
                f"LLM budget reached: ${spent:.4f} spent of ${self.budget_usd:.2f} "
                "(raise LLM_BUDGET_USD)"
            )

    def record(self, model: str, usage: Usage) -> None:
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO billing.llm_spend (model, calls, cost_usd) VALUES (%s, %s, %s)",
                    (model, usage.calls, usage.cost_usd),
                )
        except Exception as e:
            log.error(
                "spend record failed",
                extra={
                    "model": model,
                    "usd": usage.cost_usd,
                    "error": f"{type(e).__name__}: {e}",
                },
            )

    def import_file(self, path: Path) -> float:
        """Carry a JSON spend file's total over, once (idempotent per file name).
        Returns the amount imported (0.0 if already imported or no file)."""
        if not path.exists():
            return 0.0
        data = json.loads(path.read_text())
        by_model: dict[str, float] = data.get("by_model") or {}
        if not by_model and data.get("total_usd"):
            by_model = {"unknown": float(data["total_usd"])}
        source = f"import:{path.name}"
        biggest = max(by_model, key=lambda m: by_model[m]) if by_model else None
        with self.connect() as conn:
            # Serialize concurrent imports, then check: imports happen once. An
            # advisory lock, because LOCK TABLE would need UPDATE/DELETE rights
            # the append-only role doesn't have.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('querycraft:spend-import'))")
            if conn.execute(
                "SELECT 1 FROM billing.llm_spend WHERE source = %s LIMIT 1", (source,)
            ).fetchone():
                return 0.0
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO billing.llm_spend (model, calls, cost_usd, source)"
                    " VALUES (%s, %s, %s, %s)",
                    [
                        # The file doesn't split calls by model: all on the biggest.
                        (m, int(data.get("calls", 0)) if m == biggest else 0, cost, source)
                        for m, cost in by_model.items()
                    ],
                )
        return round(sum(by_model.values()), 9)


def make_ledger(settings: Settings, connector: Connector | None = None) -> Ledger:
    """The ledger LLM_SPEND_STORE asks for. `connector` lets the HTTP service
    share its connection pool; otherwise each use opens a connection."""
    if settings.llm_spend_store == "postgres":
        return PostgresSpendLedger(
            connector or direct(settings.require_app_url()), settings.llm_budget_usd
        )
    return SpendLedger(Path(settings.llm_spend_file), settings.llm_budget_usd)


@dataclass
class Generation:
    draft: SqlDraft
    assistant_content: Any  # passed back unchanged on repair turns
    usage: Usage
    model: str = ""  # the model that produced the draft


@dataclass
class Conversation:
    """Append-only message history for one question."""

    system_prefix: str
    messages: list[dict[str, Any]] = field(default_factory=list)


class SqlGenerator(Protocol):
    def generate(self, conv: Conversation) -> Generation: ...

    def explain(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
    ) -> tuple[str, Usage]: ...


class StreamingExplainer(Protocol):
    """Optional: a generator that can stream the plain-language answer.

    on_delta receives each piece of text as the model writes it. on_restart
    means "discard what you have": the model failed mid-answer and the next
    model in the failover chain starts again from the beginning.
    """

    def explain_stream(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
        on_delta: Callable[[str], None],
        on_restart: Callable[[], None],
    ) -> tuple[str, Usage]: ...


def _estimate_tokens(text: str) -> int:
    """About 4 characters per token: used only when a provider reports no usage."""
    return max(1, len(text) // 4)


ANSWER_SYSTEM = (
    "You explain query results to a business user in 1-3 plain sentences of plain text "
    "(no markdown, no bullet points). "
    "State the key numbers with units (BRL, %, days). Do not mention SQL, tables "
    "or columns. If the result is empty, say so. If rows were truncated, say the "
    "answer covers the first rows only."
)


class OpenAICompatibleClient:
    """SqlGenerator for any OpenAI-compatible chat API, with model failover."""

    def __init__(
        self,
        settings: Settings,
        client: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        ledger: Ledger | None = None,
    ) -> None:
        self.settings = settings
        self.provider = PROVIDERS[settings.llm_provider]
        self.models = _model_chain(settings, self.provider)
        self.prices = {m: price_for(settings, m) for m in self.models}
        self.ledger = ledger or make_ledger(settings)
        self._clock = clock
        self._down_until: dict[str, float] = {}
        if client is None:
            key = settings.api_key_for(settings.llm_provider)
            if self.provider.needs_key and not key:
                raise ConfigError(
                    f"{settings.llm_provider.upper()}_API_KEY is not set (see .env.example)"
                )
            client = openai.OpenAI(
                api_key=key or "not-needed",
                base_url=settings.llm_base_url or self.provider.base_url,
                timeout=settings.llm_timeout_s,
                max_retries=settings.llm_max_retries,
            )
        self.client = client

    @property
    def model(self) -> str:
        return self.models[0]

    # -------------------------------------------------------------- transport
    def _complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        kind: str,
        on_delta: Callable[[str], None] | None = None,
        **extra: Any,
    ) -> tuple[Any, Usage]:
        """One model call, recorded in the call log and traced as a generation.
        With on_delta the response is streamed: each piece of text is passed on
        as it arrives, and the return value is the same as without it."""
        with tracing.tracer().start_as_current_span(f"llm.{kind}") as span:
            span.set_attribute("langfuse.observation.type", "generation")
            span.set_attribute("gen_ai.system", self.settings.llm_provider)
            span.set_attribute("gen_ai.request.model", model)
            span.set_attribute("querycraft.stream", on_delta is not None)
            span.set_attribute(
                "langfuse.observation.input", tracing.as_json(self._redact_messages(messages))
            )
            started = datetime.now(UTC)
            t0 = time.perf_counter()
            try:
                if on_delta is None:
                    raw, usage = self._send(model, messages, **extra)
                else:
                    raw, usage = self._send_stream(model, messages, on_delta, **extra)
            except BudgetExceededError:
                raise  # nothing was sent
            except Exception as e:  # recorded, then re-raised unchanged
                _log_call(
                    LLMCall(
                        kind,
                        model,
                        ok=False,
                        started_at=started,
                        error=str(e)[:2000],
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                    )
                )
                tracing.mark_error(span, str(e)[:500])
                raise
            finish = raw.choices[0].finish_reason if raw.choices else None
            _log_call(
                LLMCall(
                    kind,
                    model,
                    ok=True,
                    started_at=started,
                    finish_reason=finish,
                    input_tokens=usage.input_tokens,
                    cached_tokens=usage.cache_read_tokens,
                    output_tokens=usage.output_tokens,
                    cost_usd=usage.cost_usd,
                    latency_ms=usage.latency_ms,
                )
            )
            content = (raw.choices[0].message.content or "") if raw.choices else ""
            span.set_attribute("gen_ai.response.model", getattr(raw, "model", None) or model)
            span.set_attribute("gen_ai.response.finish_reasons", [finish or ""])
            span.set_attribute("gen_ai.usage.input_tokens", usage.input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
            span.set_attribute(
                "langfuse.observation.usage_details",
                tracing.as_json(
                    {
                        "input": usage.input_tokens - usage.cache_read_tokens,
                        "input_cached_tokens": usage.cache_read_tokens,
                        "output": usage.output_tokens,
                    }
                ),
            )
            span.set_attribute(
                "langfuse.observation.cost_details", tracing.as_json({"total": usage.cost_usd})
            )
            span.set_attribute("langfuse.observation.output", self._maybe_redact(content) or "")
            return raw, usage

    def _maybe_redact(self, text: str | None) -> str | None:
        return redact(text) if self.settings.audit_redact_pii else text

    def _redact_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**m, "content": self._maybe_redact(str(m.get("content", "")))} for m in messages]

    def _request(self, model: str, messages: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            self.provider.token_param: self.settings.llm_max_tokens,
            **extra,
        }
        effort = self.settings.llm_reasoning_effort
        if self.settings.llm_provider == "openrouter":
            body: dict[str, Any] = {"usage": {"include": True}}  # ask for billed cost
            if effort:
                body["reasoning"] = {"effort": effort}
            kwargs["extra_body"] = body
        elif effort:
            kwargs["reasoning_effort"] = effort
        return kwargs

    @staticmethod
    def _provider_error(model: str, e: Exception) -> Exception | None:
        """Map an SDK error to ours: unavailable errors fail over, others don't."""
        if isinstance(e, openai.NotFoundError):
            return LLMModelNotFoundError(f"model '{model}' not found: {e.message}")
        if isinstance(
            e, openai.APIConnectionError | openai.RateLimitError | openai.InternalServerError
        ):
            return LLMUnavailableError(f"{model}: {type(e).__name__}: {e}")
        if isinstance(e, openai.APIStatusError):
            if e.status_code >= 500:  # OpenRouter uses 502/503 when no host can serve
                return LLMUnavailableError(f"{model}: HTTP {e.status_code}: {e.message}")
            return LLMError(f"{type(e).__name__} ({e.status_code}): {e.message}")
        return None  # anything else propagates unchanged, as before

    def _log_usage(self, model: str, finish: str | None, usage: Usage, stream: bool) -> None:
        log.info(
            "llm call",
            extra={
                "provider": self.settings.llm_provider,
                "model": model,
                "finish": finish,
                "in": usage.input_tokens,
                "cached": usage.cache_read_tokens,
                "out": usage.output_tokens,
                "usd": usage.cost_usd,
                "ms": usage.latency_ms,
                "stream": stream,
            },
        )

    def _send(self, model: str, messages: list[dict[str, Any]], **extra: Any) -> tuple[Any, Usage]:
        self.ledger.check()
        kwargs = self._request(model, messages, **extra)
        start = time.perf_counter()
        try:
            raw = self.client.chat.completions.create(**kwargs)
        except openai.OpenAIError as e:
            mapped = self._provider_error(model, e)
            if mapped is None:
                raise
            raise mapped from e
        latency = (time.perf_counter() - start) * 1000
        usage = usage_from_response(self.prices[model], raw, latency, model)
        self.ledger.record(model, usage)
        self._log_usage(model, raw.choices[0].finish_reason if raw.choices else None, usage, False)
        return raw, usage

    def _send_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        on_delta: Callable[[str], None],
        **extra: Any,
    ) -> tuple[Any, Usage]:
        """Streamed call. Returns a response shaped like a non-streamed one, so
        the call log, the spend ledger and tracing treat both the same way."""
        self.ledger.check()
        kwargs = self._request(model, messages, **extra)
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}  # usage arrives in the last chunk
        parts: list[str] = []
        reported: Any = None
        finish: str | None = None
        served_by = model
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        start = time.perf_counter()

        def estimated() -> SimpleNamespace:
            return SimpleNamespace(
                prompt_tokens=_estimate_tokens("x" * prompt_chars),
                completion_tokens=_estimate_tokens("".join(parts)),
                prompt_tokens_details=None,
                cost=None,
            )

        try:
            for chunk in self.client.chat.completions.create(**kwargs):
                served_by = getattr(chunk, "model", None) or served_by
                if getattr(chunk, "usage", None) is not None:
                    reported = chunk.usage
                for choice in chunk.choices or []:
                    if choice.finish_reason:
                        finish = choice.finish_reason
                    piece = getattr(choice.delta, "content", None) if choice.delta else None
                    if piece:
                        parts.append(piece)
                        on_delta(piece)
        except (openai.OpenAIError, httpx2.HTTPError) as e:
            if parts:  # it failed mid-answer: what was generated is still billed
                latency = (time.perf_counter() - start) * 1000
                partial = SimpleNamespace(usage=estimated(), choices=[])
                self.ledger.record(
                    model, usage_from_response(self.prices[model], partial, latency, model)
                )
            # A connection dropped mid-stream surfaces as a bare httpx error
            # (httpx2) while iterating: treat it like a refused connection (fail over).
            mapped = (
                self._provider_error(model, e)
                if isinstance(e, openai.OpenAIError)
                else LLMUnavailableError(f"{model}: stream broke: {type(e).__name__}")
            )
            if mapped is None:
                raise
            raise mapped from e
        latency = (time.perf_counter() - start) * 1000
        if reported is None:
            log.warning("streamed call reported no usage; tokens estimated", extra={"model": model})
            reported = estimated()
        text = "".join(parts)
        raw = SimpleNamespace(
            model=served_by,
            usage=reported,
            choices=[
                SimpleNamespace(
                    finish_reason=finish, message=SimpleNamespace(content=text, refusal=None)
                )
            ],
        )
        usage = usage_from_response(self.prices[model], raw, latency, model)
        self.ledger.record(model, usage)
        self._log_usage(model, finish, usage, True)
        return raw, usage

    def _with_failover(self, call: Callable[[str], T]) -> T:
        """Run call(model) on each model in order until one succeeds."""
        now = self._clock()
        healthy = [m for m in self.models if self._down_until.get(m, 0.0) <= now]
        order = healthy or self.models  # all cooling down: try them anyway
        last: LLMError | None = None
        errors: list[str] = []
        for i, model in enumerate(order):
            try:
                return call(model)
            except (LLMUnavailableError, LLMOutputError) as e:
                if isinstance(e, LLMUnavailableError):
                    self._down_until[model] = self._clock() + self.settings.llm_cooldown_s
                last = e
                errors.append(str(e))
                if i + 1 < len(order):
                    log.warning(
                        "llm failover",
                        extra={"failed": model, "next": order[i + 1], "error": str(e)},
                    )
        kind = type(last) if last is not None else LLMUnavailableError
        raise kind("all models failed: " + " | ".join(errors)) from last

    # -------------------------------------------------------------- SQL draft
    def generate(self, conv: Conversation) -> Generation:
        messages = [{"role": "system", "content": conv.system_prefix}, *conv.messages]
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": "sql_draft", "strict": True, "schema": SQL_DRAFT_SCHEMA},
        }
        spent = Usage()  # includes calls on models that failed over

        def attempt(model: str) -> Generation:
            last_error = "no response"
            for n in (1, 2):  # one retry on malformed output, per model
                raw, usage = self._complete(model, messages, "sql", response_format=response_format)
                spent.add(usage)
                if not raw.choices:
                    last_error = "no choices returned"
                    continue
                choice = raw.choices[0]
                refusal = getattr(choice.message, "refusal", None)
                if refusal:
                    raise LLMRefusalError(f"model declined the request: {refusal}")
                if choice.finish_reason == "length":
                    raise LLMError("output cut off (finish_reason=length): raise LLM_MAX_TOKENS")
                text = choice.message.content or ""
                try:
                    draft = SqlDraft.model_validate_json(_extract_json(text))
                except (ValidationError, ValueError) as e:
                    last_error = f"invalid structured output: {str(e).splitlines()[0]}"
                    log.warning("retrying after bad output", extra={"model": model, "attempt": n})
                    continue
                return Generation(draft, text, spent, model)
            raise LLMOutputError(f"{model}: {last_error}")

        return self._with_failover(attempt)

    # -------------------------------------------------------------- answer
    @staticmethod
    def _explain_messages(
        question: str, columns: list[str], rows: list[tuple[Any, ...]], truncated: bool
    ) -> list[dict[str, Any]]:
        preview = [dict(zip(columns, r, strict=False)) for r in rows[:30]]
        content = (
            f"Question: {question}\n"
            f"Result ({len(rows)} rows{', truncated' if truncated else ''}; first 30 shown):\n"
            f"{json.dumps(preview, default=str, ensure_ascii=False)}"
        )
        return [
            {"role": "system", "content": ANSWER_SYSTEM},
            {"role": "user", "content": content},
        ]

    def explain(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
    ) -> tuple[str, Usage]:
        messages = self._explain_messages(question, columns, rows, truncated)
        spent = Usage()

        def attempt(model: str) -> tuple[str, Usage]:
            raw, usage = self._complete(model, messages, "answer")
            spent.add(usage)
            text = (raw.choices[0].message.content or "").strip() if raw.choices else ""
            if not text:
                raise LLMOutputError(f"{model}: empty answer from model")
            return text, spent

        return self._with_failover(attempt)

    def explain_stream(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
        on_delta: Callable[[str], None],
        on_restart: Callable[[], None],
    ) -> tuple[str, Usage]:
        """explain(), streamed. Same prompt, same failover: if a model fails after
        it has started writing, on_restart() tells the caller to discard the
        partial text before the next model starts again."""
        messages = self._explain_messages(question, columns, rows, truncated)
        spent = Usage()
        started = [False]

        def emit(piece: str) -> None:
            started[0] = True
            on_delta(piece)

        def attempt(model: str) -> tuple[str, Usage]:
            if started[0]:
                on_restart()
                started[0] = False
            raw, usage = self._complete(model, messages, "answer", on_delta=emit)
            spent.add(usage)
            text = (raw.choices[0].message.content or "").strip() if raw.choices else ""
            if not text:
                raise LLMOutputError(f"{model}: empty answer from model")
            return text, spent

        return self._with_failover(attempt)


def _model_chain(settings: Settings, provider: Provider) -> list[str]:
    primary = settings.llm_model or provider.default_model
    if settings.llm_fallback_models is None:
        backups: list[str] = list(provider.default_fallbacks)
    else:
        backups = [m.strip() for m in settings.llm_fallback_models.split(",") if m.strip()]
    chain: list[str] = []
    for m in [primary, *backups]:
        if m not in chain:
            chain.append(m)
    return chain


def _extract_json(text: str) -> str:
    """Tolerate providers that wrap JSON in ```json fences despite response_format."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model output")
    return t[start : end + 1]
