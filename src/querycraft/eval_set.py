"""Schema and loader for the evaluation set (eval/*.jsonl).

Validating the file catches typos (unknown difficulty, duplicate ids, a
question that should be answered but has no gold SQL) before they silently
corrupt accuracy numbers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class EvalItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^q\d{3,}$")
    question: str = Field(min_length=5)
    difficulty: Literal["easy", "medium", "hard", "ambiguous"]
    tags: list[str] = Field(default_factory=list)
    gold_sql: str | None = None
    # answer: run SQL and return results; clarify: ask a follow-up question;
    # refuse: out of scope or unsafe request.
    expected_behavior: Literal["answer", "clarify", "refuse"] = "answer"
    note: str | None = None

    @model_validator(mode="after")
    def _gold_sql_matches_behavior(self) -> EvalItem:
        if self.expected_behavior == "answer" and not self.gold_sql:
            raise ValueError("gold_sql is required when expected_behavior is 'answer'")
        if self.expected_behavior != "answer" and self.gold_sql:
            raise ValueError(
                f"gold_sql must be empty when expected_behavior is '{self.expected_behavior}'"
            )
        return self


class EvalSetError(ValueError):
    pass


def load_eval_set(path: Path) -> list[EvalItem]:
    items: list[EvalItem] = []
    errors: list[str] = []
    seen: set[str] = set()

    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                item = EvalItem.model_validate(json.loads(line))
            except json.JSONDecodeError as e:
                errors.append(f"line {lineno}: invalid JSON: {e.msg}")
                continue
            except ValidationError as e:
                for err in e.errors():
                    loc = ".".join(str(p) for p in err["loc"]) or "item"
                    errors.append(f"line {lineno}: {loc}: {err['msg']}")
                continue
            if item.id in seen:
                errors.append(f"line {lineno}: duplicate id {item.id}")
            seen.add(item.id)
            items.append(item)

    if errors:
        raise EvalSetError(f"{path}: {len(errors)} problem(s)\n  " + "\n  ".join(errors))
    if not items:
        raise EvalSetError(f"{path}: no questions found")
    return items
