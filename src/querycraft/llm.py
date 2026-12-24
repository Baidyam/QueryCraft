"""LLM integration: turn a prompt into a validated SqlDraft, and results into
a short answer. Provider-neutral.

One client speaks the OpenAI chat-completions protocol, which Gemini, Mistral
and Ollama also expose, so switching provider is a config change
(LLM_PROVIDER), not a code change. The rest of the system depends only on the
SqlGenerator protocol.

Design points:
* Structured output: response_format = strict JSON schema. Some providers
  enforce schemas loosely, so the reply is ALWAYS re-validated with pydantic
  and retried once if it doesn't match.
* Prompt layout keeps the stable prefix first, so providers with automatic
  prefix caching (OpenAI, Gemini) can reuse it.
* Spending guard: every call is priced and recorded in a ledger file; calls are
  refused once the budget is reached.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import openai
from pydantic import BaseModel, ConfigDict, ValidationError

from querycraft.config import ConfigError, Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Provider:
    base_url: str | None  # None = the OpenAI SDK default
    default_model: str
    token_param: str  # name of the max-output-tokens parameter
    needs_key: bool = True


# Model names and prices change often: check the provider's console and
# override with LLM_MODEL / LLM_PRICE_INPUT / LLM_PRICE_OUTPUT as needed.
PROVIDERS: dict[str, Provider] = {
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
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gpt-5.4-nano": (0.20, 1.25, 0.02),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    "gpt-4.1-nano": (0.10, 0.40, 0.025),
    "mistral-small-latest": (0.15, 0.60, 0.15),
}
LOCAL_PROVIDERS = {"ollama"}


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


class LLMRefusalError(LLMError):
    """The model declined the request."""


class BudgetExceededError(LLMError):
    """The recorded LLM spend has reached LLM_BUDGET_USD."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.calls += other.calls
        self.cost_usd = round(self.cost_usd + other.cost_usd, 9)
        self.latency_ms = round(self.latency_ms + other.latency_ms, 1)


def price_for(settings: Settings, model: str) -> tuple[float, float, float]:
    if settings.llm_provider in LOCAL_PROVIDERS:
        return (0.0, 0.0, 0.0)
    if settings.llm_price_input is not None and settings.llm_price_output is not None:
        return (settings.llm_price_input, settings.llm_price_output, settings.llm_price_input)
    if model in PRICES:
        return PRICES[model]
    raise ConfigError(
        f"no price known for model '{model}': set LLM_PRICE_INPUT and LLM_PRICE_OUTPUT "
        "(USD per million tokens) so the budget guard can work"
    )


def usage_from_response(prices: tuple[float, float, float], raw: Any, latency_ms: float) -> Usage:
    u = raw.usage
    inp = int(getattr(u, "prompt_tokens", 0) or 0)
    out = int(getattr(u, "completion_tokens", 0) or 0)
    details = getattr(u, "prompt_tokens_details", None)
    cached = int(getattr(details, "cached_tokens", 0) or 0)
    p_in, p_out, p_cached = prices
    cost = ((inp - cached) * p_in + cached * p_cached + out * p_out) / 1_000_000
    return Usage(inp, out, cached, 0, 1, round(cost, 9), round(latency_ms, 1))


class SpendLedger:
    """Running total of LLM spend, persisted to a small JSON file.

    Good enough for a single-user CLI. A multi-instance service would keep this
    in the app database or Redis instead (docs/ARCHITECTURE.md, Phase D).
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
        data: dict[str, Any] = json.loads(self.path.read_text()) if self.path.exists() else {}
        data["total_usd"] = round(float(data.get("total_usd", 0.0)) + usage.cost_usd, 9)
        data["calls"] = int(data.get("calls", 0)) + usage.calls
        by_model: dict[str, float] = data.setdefault("by_model", {})
        by_model[model] = round(by_model.get(model, 0.0) + usage.cost_usd, 9)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)  # atomic: never leaves a half-written ledger


@dataclass
class Generation:
    draft: SqlDraft
    assistant_content: Any  # passed back unchanged on repair turns
    usage: Usage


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


ANSWER_SYSTEM = (
    "You explain query results to a business user in 1-3 plain sentences. "
    "State the key numbers with units (BRL, %, days). Do not mention SQL, tables "
    "or columns. If the result is empty, say so. If rows were truncated, say the "
    "answer covers the first rows only."
)


class OpenAICompatibleClient:
    """SqlGenerator for any OpenAI-compatible chat API (OpenAI, Gemini, Mistral, Ollama)."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.settings = settings
        self.provider = PROVIDERS[settings.llm_provider]
        self.model = settings.llm_model or self.provider.default_model
        self.prices = price_for(settings, self.model)
        self.ledger = SpendLedger(Path(settings.llm_spend_file), settings.llm_budget_usd)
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
            )
        self.client = client

    # -------------------------------------------------------------- transport
    def _complete(self, messages: list[dict[str, Any]], **extra: Any) -> tuple[Any, Usage]:
        self.ledger.check()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            self.provider.token_param: self.settings.llm_max_tokens,
            **extra,
        }
        if self.settings.llm_reasoning_effort:
            kwargs["reasoning_effort"] = self.settings.llm_reasoning_effort
        start = time.perf_counter()
        try:
            raw = self.client.chat.completions.create(**kwargs)
        except (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError) as e:
            raise LLMUnavailableError(f"{type(e).__name__}: {e}") from e
        except openai.APIStatusError as e:
            raise LLMError(f"{type(e).__name__} ({e.status_code}): {e.message}") from e
        usage = usage_from_response(self.prices, raw, (time.perf_counter() - start) * 1000)
        self.ledger.record(self.model, usage)
        log.info(
            "llm call",
            extra={
                "provider": self.settings.llm_provider,
                "model": self.model,
                "finish": raw.choices[0].finish_reason if raw.choices else None,
                "in": usage.input_tokens,
                "cached": usage.cache_read_tokens,
                "out": usage.output_tokens,
                "usd": usage.cost_usd,
                "ms": usage.latency_ms,
            },
        )
        return raw, usage

    # -------------------------------------------------------------- SQL draft
    def generate(self, conv: Conversation) -> Generation:
        messages = [{"role": "system", "content": conv.system_prefix}, *conv.messages]
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": "sql_draft", "strict": True, "schema": SQL_DRAFT_SCHEMA},
        }
        total = Usage()
        last_error = "no response"
        for attempt in (1, 2):  # one retry on malformed output
            raw, usage = self._complete(messages, response_format=response_format)
            total.add(usage)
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
                log.warning("retrying after bad output", extra={"attempt": attempt})
                continue
            return Generation(draft, text, total)
        raise LLMError(last_error)

    # -------------------------------------------------------------- answer
    def explain(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
    ) -> tuple[str, Usage]:
        preview = [dict(zip(columns, r, strict=False)) for r in rows[:30]]
        content = (
            f"Question: {question}\n"
            f"Result ({len(rows)} rows{', truncated' if truncated else ''}; first 30 shown):\n"
            f"{json.dumps(preview, default=str, ensure_ascii=False)}"
        )
        raw, usage = self._complete(
            [{"role": "system", "content": ANSWER_SYSTEM}, {"role": "user", "content": content}]
        )
        text = (raw.choices[0].message.content or "").strip() if raw.choices else ""
        if not text:
            raise LLMError("empty answer from model")
        return text, usage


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
