"""Semantic layer: business glossary (semantic/glossary.yaml) and few-shot
examples (semantic/examples.jsonl)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Term(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    definition: str = Field(min_length=5)
    sql: str | None = None
    synonyms: list[str] = Field(default_factory=list)


class Pitfall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    note: str = Field(min_length=5)


class Glossary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    terms: dict[str, Term]
    pitfalls: list[Pitfall] = Field(default_factory=list)

    @property
    def pitfall_ids(self) -> set[str]:
        return {p.id for p in self.pitfalls}

    def match(self, question: str) -> list[str]:
        """Glossary term keys whose name or synonyms appear in the question."""
        found: list[str] = []
        for key, term in self.terms.items():
            phrases = [key.replace("_", " "), *term.synonyms]
            if any(_phrase_re(p).search(question) for p in phrases):
                found.append(key)
        return found

    def render(self) -> str:
        """Deterministic text for the (cached) prompt prefix."""
        lines = ["BUSINESS DEFINITIONS (follow exactly):"]
        for key in sorted(self.terms):
            t = self.terms[key]
            line = f"- {key}: {t.definition}"
            if t.sql:
                line += f" SQL: {t.sql}"
            if t.synonyms:
                line += f" (also called: {', '.join(t.synonyms)})"
            lines.append(line)
        lines.append("")
        lines.append("KNOWN PITFALLS (avoid):")
        lines.extend(f"- {p.id}: {p.note}" for p in self.pitfalls)
        return "\n".join(lines)


def _phrase_re(phrase: str) -> re.Pattern[str]:
    # Whole-word, case-insensitive, tolerant of a plural suffix ("sales" ~ "sale").
    return re.compile(r"\b" + re.escape(phrase.lower()) + r"(s|es)?\b", re.IGNORECASE)


def load_glossary(path: Path) -> Glossary:
    with path.open(encoding="utf-8") as f:
        return Glossary.model_validate(yaml.safe_load(f))


class Example(BaseModel):
    """A worked question -> response pair shown to the model (few-shot).

    Kept separate from the eval set on purpose: showing eval answers to the
    model would inflate accuracy (train/test contamination).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^ex\d{2,}$")
    question: str = Field(min_length=5)
    intent: Literal["answer", "clarify", "refuse"]
    sql: str | None = None
    clarifying_question: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _fields_match_intent(self) -> Example:
        if self.intent == "answer" and not self.sql:
            raise ValueError("answer examples need sql")
        if self.intent == "clarify" and not self.clarifying_question:
            raise ValueError("clarify examples need clarifying_question")
        return self


def load_examples(path: Path) -> list[Example]:
    with path.open(encoding="utf-8") as f:
        return [Example.model_validate(json.loads(line)) for line in f if line.strip()]
