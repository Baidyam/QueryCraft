"""Claude integration: turn a prompt into a validated SqlDraft, and results
into a short answer.

Design points:
* Structured outputs (output_config.format = JSON schema) so the reply is
  always a parseable object, never free text to regex.
* Prompt caching: the stable prefix is one system block with cache_control.
* Refusals: server-side fallbacks ("default") re-run a declined request on a
  fallback model inside the same call.
* Every stop_reason is handled explicitly; nothing is parsed unless the model
  finished normally.
* Conversations are append-only (assistant content is passed back unchanged)
  so repair turns keep the cache and the model's thinking valid.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anthropic
from pydantic import BaseModel, ConfigDict, ValidationError

from querycraft.config import Settings

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens: (input, output, cache read). Cache writes (5 min TTL)
# cost 1.25x input. Approximate list prices, December 2026; update as needed.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


class SqlDraft(BaseModel):
    """What the model must return for every question."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal["answer", "clarify", "refuse"]
    sql: str | None
    clarifying_question: str | None
    assumptions: list[str]
    terms_used: list[str]


SQL_DRAFT_SCHEMA: dict[str, Any] = SqlDraft.model_json_schema()


class LLMError(RuntimeError):
    """The model call failed or returned no usable output."""


class LLMUnavailableError(LLMError):
    """Network, rate limit or server error after the SDK's own retries."""


class LLMRefusalError(LLMError):
    """The model (and any fallback) declined the request."""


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
        self.cost_usd = round(self.cost_usd + other.cost_usd, 6)
        self.latency_ms = round(self.latency_ms + other.latency_ms, 1)


def usage_from_response(model: str, raw: Any, latency_ms: float) -> Usage:
    u = raw.usage
    inp = int(getattr(u, "input_tokens", 0) or 0)
    out = int(getattr(u, "output_tokens", 0) or 0)
    cr = int(getattr(u, "cache_read_input_tokens", 0) or 0)
    cw = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
    p_in, p_out, p_cr = PRICES.get(model, (0.0, 0.0, 0.0))
    cost = (inp * p_in + out * p_out + cr * p_cr + cw * p_in * 1.25) / 1_000_000
    return Usage(inp, out, cr, cw, 1, round(cost, 6), round(latency_ms, 1))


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


def _text_of(raw: Any) -> str:
    texts = [b.text for b in raw.content if getattr(b, "type", None) == "text"]
    if not texts:
        raise LLMError("model returned no text block")
    return str(texts[-1])


class ClaudeClient:
    """SqlGenerator backed by the Claude API (official anthropic SDK)."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.settings = settings
        self.client = client or anthropic.Anthropic(timeout=settings.llm_timeout_s)

    # -------------------------------------------------------------- transport
    def _create(self, **kwargs: Any) -> tuple[Any, Usage]:
        start = time.perf_counter()
        try:
            if self.settings.llm_fallbacks:
                raw = self.client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **kwargs
                )
            else:
                raw = self.client.messages.create(**kwargs)
        except (
            anthropic.APIConnectionError,
            anthropic.RateLimitError,
            anthropic.InternalServerError,
        ) as e:
            raise LLMUnavailableError(f"{type(e).__name__}: {e}") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"{type(e).__name__} ({e.status_code}): {e.message}") from e
        usage = usage_from_response(kwargs["model"], raw, (time.perf_counter() - start) * 1000)
        log.info(
            "llm call",
            extra={
                "model": getattr(raw, "model", kwargs["model"]),
                "stop": raw.stop_reason,
                "in": usage.input_tokens,
                "cache_read": usage.cache_read_tokens,
                "cache_write": usage.cache_write_tokens,
                "out": usage.output_tokens,
                "usd": usage.cost_usd,
                "ms": usage.latency_ms,
            },
        )
        return raw, usage

    # -------------------------------------------------------------- SQL draft
    def generate(self, conv: Conversation) -> Generation:
        kwargs: dict[str, Any] = {
            "model": self.settings.llm_model,
            "max_tokens": self.settings.llm_max_tokens,
            "system": [
                {"type": "text", "text": conv.system_prefix, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": conv.messages,
            "output_config": {
                "effort": self.settings.llm_effort,
                "format": {"type": "json_schema", "schema": SQL_DRAFT_SCHEMA},
            },
        }
        total = Usage()
        # One retry if the output failed schema enforcement (resending can succeed).
        for attempt in (1, 2):
            raw, usage = self._create(**kwargs)
            total.add(usage)
            stop = raw.stop_reason
            if stop == "end_turn":
                try:
                    draft = SqlDraft.model_validate_json(_text_of(raw))
                except (ValidationError, json.JSONDecodeError) as e:
                    if attempt == 1:
                        continue
                    raise LLMError(f"invalid structured output: {e}") from e
                return Generation(draft, raw.content, total)
            if stop == "schema_enforcement_failed" and attempt == 1:
                continue
            if stop == "refusal":
                category = getattr(getattr(raw, "stop_details", None), "category", None)
                raise LLMRefusalError(f"model declined the request (category={category})")
            raise LLMError(f"no usable output (stop_reason={stop})")
        raise LLMError("no usable output after retry")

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
        raw, usage = self._create(
            model=self.settings.llm_model,
            max_tokens=4_000,
            system=ANSWER_SYSTEM,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": self.settings.llm_answer_effort},
        )
        if raw.stop_reason != "end_turn":
            raise LLMError(f"no usable answer (stop_reason={raw.stop_reason})")
        return _text_of(raw).strip(), usage
