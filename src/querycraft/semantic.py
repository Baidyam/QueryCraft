"""Schema and loader for the business glossary (semantic/glossary.yaml)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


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


def load_glossary(path: Path) -> Glossary:
    with path.open(encoding="utf-8") as f:
        return Glossary.model_validate(yaml.safe_load(f))
