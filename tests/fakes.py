"""Test doubles for the LLM layer (no network, no cost)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from querycraft.llm import Conversation, Generation, SqlDraft, Usage


def draft(
    intent: str = "answer",
    sql: str | None = None,
    clarifying_question: str | None = None,
) -> SqlDraft:
    return SqlDraft(
        intent=intent,  # type: ignore[arg-type]
        sql=sql,
        clarifying_question=clarifying_question,
        assumptions=[],
        terms_used=[],
    )


@dataclass
class ScriptedGenerator:
    """Returns pre-scripted drafts in order and records every conversation."""

    drafts: list[SqlDraft]
    answer: str = "Here is the answer."
    seen: list[list[dict[str, Any]]] = field(default_factory=list)

    def generate(self, conv: Conversation) -> Generation:
        self.seen.append(list(conv.messages))
        d = self.drafts.pop(0)
        return Generation(d, [{"type": "text", "text": d.model_dump_json()}], Usage(calls=1))

    def explain(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
    ) -> tuple[str, Usage]:
        return self.answer, Usage(calls=1)


def response(
    stop_reason: str = "end_turn",
    payload: dict[str, Any] | None = None,
    text: str | None = None,
    category: str | None = None,
) -> SimpleNamespace:
    body = text if text is not None else json.dumps(payload or {})
    return SimpleNamespace(
        stop_reason=stop_reason,
        model="claude-opus-5-6",
        content=[SimpleNamespace(type="text", text=body)],
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=50,
            cache_read_input_tokens=2500,
            cache_creation_input_tokens=0,
        ),
        stop_details=SimpleNamespace(category=category) if category else None,
    )


class FakeAnthropic:
    """Mimics the parts of anthropic.Anthropic that ClaudeClient uses."""

    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create_beta))

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append({"endpoint": "messages", **kwargs})
        return self.responses.pop(0)

    def _create_beta(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append({"endpoint": "beta", **kwargs})
        return self.responses.pop(0)
