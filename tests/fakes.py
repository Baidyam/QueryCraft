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
        return Generation(d, d.model_dump_json(), Usage(calls=1))

    def explain(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
    ) -> tuple[str, Usage]:
        return self.answer, Usage(calls=1)

    def explain_stream(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        truncated: bool,
        on_delta: Any,
        on_restart: Any,
    ) -> tuple[str, Usage]:
        """The scripted answer, a few characters at a time."""
        for i in range(0, len(self.answer), 4):
            on_delta(self.answer[i : i + 4])
        return self.answer, Usage(calls=1)


def response(
    finish_reason: str = "stop",
    payload: dict[str, Any] | None = None,
    text: str | None = None,
    refusal: str | None = None,
    prompt_tokens: int = 3000,
    completion_tokens: int = 50,
    cached_tokens: int = 2500,
) -> SimpleNamespace:
    """A chat.completions response shaped like the openai SDK's."""
    body = text if text is not None else json.dumps(payload or {})
    message = SimpleNamespace(role="assistant", content=body, refusal=refusal)
    return SimpleNamespace(
        choices=[SimpleNamespace(index=0, finish_reason=finish_reason, message=message)],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
        ),
    )


def stream(
    pieces: list[str],
    *,
    usage: bool = True,
    fail_with: Exception | None = None,
    prompt_tokens: int = 3000,
    completion_tokens: int = 50,
) -> Any:
    """A streamed chat.completions response: one chunk per piece, then a final
    chunk carrying usage (OpenAI's include_usage), or an error part-way."""

    def chunks() -> Any:
        for piece in pieces:
            delta = SimpleNamespace(content=piece)
            yield SimpleNamespace(
                model=None,
                usage=None,
                choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)],
            )
        if fail_with is not None:
            raise fail_with
        last = SimpleNamespace(index=0, delta=SimpleNamespace(content=None), finish_reason="stop")
        yield SimpleNamespace(model=None, usage=None, choices=[last])
        if usage:
            yield SimpleNamespace(
                model=None,
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )

    return chunks()


class FakeOpenAI:
    """Mimics the part of openai.OpenAI that OpenAICompatibleClient uses."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
