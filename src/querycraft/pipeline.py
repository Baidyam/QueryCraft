"""The question -> answer pipeline (see docs/ARCHITECTURE.md section 3).

    build prompt -> generate draft -> clarify/refuse? -> guard + cost gate + execute
                 -> on failure: send the error back for repair (max N times)
                 -> explain the result in plain language

A fixed, code-controlled pipeline rather than a free-roaming agent: each stage
is observable, testable and evaluated on its own.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import psycopg

from querycraft.config import Settings
from querycraft.db import QueryCostError, run_readonly_query
from querycraft.llm import (
    Conversation,
    LLMError,
    LLMRefusalError,
    SqlDraft,
    SqlGenerator,
    Usage,
)
from querycraft.prompts import PromptBuilder
from querycraft.sql_guard import UnsafeSQLError

log = logging.getLogger(__name__)

Status = Literal["answered", "clarify", "refused", "failed"]
Stage = Literal["guard", "cost", "execute"]


@dataclass
class Attempt:
    sql: str
    stage: Stage | None = None  # where it failed; None = succeeded
    error: str | None = None


@dataclass
class AskResult:
    question: str
    status: Status
    answer: str | None = None
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    truncated: bool = False
    clarifying_question: str | None = None
    assumptions: list[str] = field(default_factory=list)
    terms_used: list[str] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    error: str | None = None
    usage: Usage = field(default_factory=Usage)
    timings_ms: dict[str, float] = field(default_factory=dict)

    @property
    def repairs(self) -> int:
        return max(0, len(self.attempts) - 1)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["rows"] = [list(r) for r in self.rows]
        d["repairs"] = self.repairs
        return d


ConnFactory = Callable[[], psycopg.Connection[Any]]


class QueryEngine:
    def __init__(
        self,
        settings: Settings,
        prompts: PromptBuilder,
        generator: SqlGenerator,
        connect: ConnFactory,
    ) -> None:
        self.settings = settings
        self.prompts = prompts
        self.generator = generator
        self.connect = connect
        self.allowed_tables = prompts.catalog.table_names
        self._prefix = prompts.stable_prefix()  # identical bytes every request -> cache hits

    def ask(self, question: str, *, explain: bool = True) -> AskResult:
        result = AskResult(question=question, status="failed")
        t0 = time.perf_counter()
        conv = Conversation(
            system_prefix=self._prefix,
            messages=[{"role": "user", "content": self.prompts.user_message(question)}],
        )
        try:
            self._run(conv, result, explain=explain)
        except LLMRefusalError as e:
            result.status, result.error = "refused", str(e)
        except LLMError as e:
            result.status, result.error = "failed", str(e)
        result.timings_ms["total"] = round((time.perf_counter() - t0) * 1000, 1)
        log.info(
            "ask finished",
            extra={
                "status": result.status,
                "repairs": result.repairs,
                "usd": result.usage.cost_usd,
                "ms": result.timings_ms["total"],
            },
        )
        return result

    # ------------------------------------------------------------------ stages
    def _run(self, conv: Conversation, result: AskResult, *, explain: bool) -> None:
        max_attempts = 1 + self.settings.max_repairs
        with self.connect() as conn:
            for _ in range(max_attempts):
                t = time.perf_counter()
                gen = self.generator.generate(conv)
                self._timing(result, "llm_generate", t)
                result.usage.add(gen.usage)
                draft = gen.draft
                result.assumptions = draft.assumptions
                result.terms_used = draft.terms_used

                if draft.intent != "answer":
                    self._finish_non_answer(draft, result)
                    return
                if not draft.sql:
                    raise LLMError("intent was 'answer' but no SQL was returned")

                attempt = Attempt(sql=draft.sql)
                result.attempts.append(attempt)
                result.sql = draft.sql
                stage, error = self._execute(conn, draft.sql, result)
                if stage is None:
                    break
                attempt.stage, attempt.error = stage, error
                log.warning("sql attempt failed", extra={"stage": stage, "error": error})
                # Append-only repair turn: the model sees its own reply and the error.
                conv.messages.append({"role": "assistant", "content": gen.assistant_content})
                conv.messages.append(
                    {"role": "user", "content": self.prompts.repair_message(stage, error)}
                )
            else:
                result.status = "failed"
                result.error = f"no working SQL after {max_attempts} attempts"
                return

        result.status = "answered"
        if explain:
            t = time.perf_counter()
            text, usage = self.generator.explain(
                result.question, result.sql or "", result.columns, result.rows, result.truncated
            )
            self._timing(result, "llm_explain", t)
            result.usage.add(usage)
            result.answer = text

    def _execute(
        self, conn: psycopg.Connection[Any], sql: str, result: AskResult
    ) -> tuple[Stage | None, str]:
        t = time.perf_counter()
        try:
            res = run_readonly_query(
                conn,
                sql,
                timeout_ms=self.settings.query_timeout_ms,
                max_rows=self.settings.query_max_rows,
                max_cost=self.settings.query_max_cost,
                allowed_tables=self.allowed_tables,
            )
        except QueryCostError as e:
            return "cost", str(e)
        except UnsafeSQLError as e:
            return "guard", str(e)
        except psycopg.Error as e:
            return "execute", (str(e).strip().splitlines() or [type(e).__name__])[0]
        finally:
            self._timing(result, "db", t)
        result.columns, result.rows, result.truncated = res.columns, res.rows, res.truncated
        return None, ""

    @staticmethod
    def _finish_non_answer(draft: SqlDraft, result: AskResult) -> None:
        if draft.intent == "clarify":
            result.status = "clarify"
            result.clarifying_question = draft.clarifying_question
        else:
            result.status = "refused"
            result.answer = draft.clarifying_question or (
                "I can only answer read-only questions about the Olist dataset."
            )

    @staticmethod
    def _timing(result: AskResult, key: str, start: float) -> None:
        result.timings_ms[key] = round(
            result.timings_ms.get(key, 0.0) + (time.perf_counter() - start) * 1000, 1
        )


def build_engine(
    settings: Settings,
    *,
    generator: SqlGenerator | None = None,
    glossary_path: str = "semantic/glossary.yaml",
    examples_path: str = "semantic/examples.jsonl",
) -> QueryEngine:
    """Wire the production engine: schema from the live DB, configured LLM as generator."""
    from pathlib import Path

    from querycraft.catalog import load_catalog
    from querycraft.db import connect
    from querycraft.llm import OpenAICompatibleClient
    from querycraft.semantic import load_examples, load_glossary

    reader_url = settings.require_reader_url()
    with connect(reader_url) as conn:
        catalog = load_catalog(conn)
    prompts = PromptBuilder(
        catalog=catalog,
        glossary=load_glossary(Path(glossary_path)),
        examples=load_examples(Path(examples_path)),
    )
    return QueryEngine(
        settings,
        prompts,
        generator or OpenAICompatibleClient(settings),
        connect=lambda: connect(reader_url),
    )
