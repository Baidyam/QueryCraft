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
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import psycopg

from querycraft import __version__, tracing
from querycraft.audit import AuditRecorder, RequestContext, RunInfo
from querycraft.config import Settings
from querycraft.db import QueryCostError, run_readonly_query
from querycraft.llm import (
    ANSWER_SYSTEM,
    BudgetExceededError,
    Conversation,
    LLMError,
    LLMRefusalError,
    SqlDraft,
    SqlGenerator,
    Usage,
    record_llm_calls,
)
from querycraft.output_filter import SafeStream, sanitize
from querycraft.pools import Connector
from querycraft.prompts import PromptBuilder
from querycraft.redact import redact
from querycraft.runinfo import fingerprint
from querycraft.sql_guard import UnsafeSQLError

if TYPE_CHECKING:
    from querycraft.pools import Pools

log = logging.getLogger(__name__)


EventSink = Callable[[str, dict[str, Any]], None]
"""Receives progress while a question is answered (used for streaming):

    status          {"step": "drafting_sql" | "repairing_sql" | "running_sql" | "explaining"}
    result          {"sql", "columns", "rows", "row_count", "truncated", "assumptions"}
    answer_delta    {"text"}: the next piece of the plain-language answer, filtered
    answer_restart  {}: discard the answer so far (a model failed mid-answer)

The final, authoritative AskResult is still what ask() returns.
"""


def _shown(text: str | None, field: str) -> str | None:
    """Model-written text the user will see, without links, images or HTML."""
    clean, removed = sanitize(text)
    if removed:
        log.warning("removed links/markup from model output  field=%s", field)
    return clean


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
    query_id: uuid.UUID = field(default_factory=uuid.uuid4)
    trace_id: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    audited: bool = False  # True once the audit row was written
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
    # Why it failed, for callers that react differently: "budget" (spend cap
    # reached) or "llm" (provider error after failover). None otherwise.
    error_kind: str | None = None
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


# Returns a context manager yielding a connection: psycopg.connect (closed after
# the block) or a pool's .connection (returned to the pool after the block).
ConnFactory = Connector


def prompt_fingerprint(stable_prefix: str) -> str:
    """Hash of everything the model is told: SQL prompt prefix + answer prompt."""
    return fingerprint(stable_prefix + "\n" + ANSWER_SYSTEM)


def current_fingerprints(
    reader_url: str,
    *,
    glossary_path: str = "semantic/glossary.yaml",
    examples_path: str = "semantic/examples.jsonl",
    questions_path: str = "eval/questions.jsonl",
) -> dict[str, str]:
    """Fingerprints of the current code, computed without any LLM (for the CI gate)."""
    from pathlib import Path

    from querycraft.catalog import load_catalog
    from querycraft.db import connect
    from querycraft.runinfo import file_fingerprint
    from querycraft.semantic import load_examples, load_glossary

    with connect(reader_url) as conn:
        catalog = load_catalog(conn)
    prompts = PromptBuilder(
        catalog=catalog,
        glossary=load_glossary(Path(glossary_path)),
        examples=load_examples(Path(examples_path)),
    )
    return {
        "prompt_hash": prompt_fingerprint(prompts.stable_prefix()),
        "glossary_hash": file_fingerprint(glossary_path),
        "questions_hash": file_fingerprint(questions_path),
    }


class QueryEngine:
    def __init__(
        self,
        settings: Settings,
        prompts: PromptBuilder,
        generator: SqlGenerator,
        connect: ConnFactory,
        recorder: AuditRecorder | None = None,
        glossary_hash: str = "unknown",
    ) -> None:
        self.settings = settings
        self.prompts = prompts
        self.generator = generator
        self.connect = connect
        self.recorder = recorder
        self.allowed_tables = prompts.catalog.table_names
        self._prefix = prompts.stable_prefix()  # identical bytes every request -> cache hits
        from querycraft.runinfo import git_sha

        self.info = RunInfo(
            app_version=__version__,
            git_sha=git_sha(),
            llm_provider=settings.llm_provider,
            primary_model=getattr(generator, "model", type(generator).__name__),
            prompt_hash=prompt_fingerprint(self._prefix),
            glossary_hash=glossary_hash,
        )

    def ask(
        self,
        question: str,
        *,
        explain: bool = True,
        ctx: RequestContext | None = None,
        on_event: EventSink | None = None,
    ) -> AskResult:
        """Answer one question: traced, recorded in the audit trail, never raises
        for model/SQL problems (they become status="failed" / "refused").
        on_event, if given, receives progress as it happens (see EventSink)."""
        ctx = ctx or RequestContext(user_id=self.settings.querycraft_user)
        result = AskResult(question=question, status="failed")
        t0 = time.perf_counter()
        attrs = {
            "langfuse.trace.name": "ask",
            "langfuse.user.id": ctx.user_id,
            "langfuse.trace.tags": [ctx.source, self.info.llm_provider],
            "langfuse.environment": self.settings.environment,
            "langfuse.release": self.info.git_sha,
            "langfuse.version": self.info.prompt_hash,
            "langfuse.trace.metadata.query_id": str(result.query_id),
            "langfuse.trace.metadata.prompt_hash": self.info.prompt_hash,
            "langfuse.trace.metadata.glossary_hash": self.info.glossary_hash,
        }
        if ctx.session_id:
            attrs["langfuse.session.id"] = ctx.session_id
        if ctx.eval_run_id:
            attrs["langfuse.trace.metadata.eval_run_id"] = str(ctx.eval_run_id)
        with (
            tracing.trace_attributes(attrs),
            tracing.tracer().start_as_current_span("ask") as span,
            record_llm_calls() as calls,
        ):
            result.trace_id = tracing.current_trace_id()
            span.set_attribute("langfuse.observation.input", self._redact(question) or "")
            conv = Conversation(
                system_prefix=self._prefix,
                messages=[{"role": "user", "content": self.prompts.user_message(question)}],
            )
            try:
                self._run(conv, result, explain=explain, emit=_Emitter(on_event, t0, result))
            except LLMRefusalError as e:
                result.status, result.error = "refused", str(e)
            except BudgetExceededError as e:
                result.status, result.error, result.error_kind = "failed", str(e), "budget"
            except LLMError as e:
                result.status, result.error, result.error_kind = "failed", str(e), "llm"
            except psycopg.OperationalError as e:
                # Couldn't get a connection (database down, or the pool exhausted
                # for DB_POOL_TIMEOUT_SECONDS). SQL errors inside a query are
                # handled per attempt and never reach here.
                log.error("database unavailable", extra={"error": f"{type(e).__name__}: {e}"})
                result.status, result.error, result.error_kind = "failed", str(e), "db"
            result.timings_ms["total"] = round((time.perf_counter() - t0) * 1000, 1)
            span.set_attribute("querycraft.status", result.status)
            span.set_attribute("querycraft.repairs", result.repairs)
            span.set_attribute(
                "langfuse.observation.output",
                tracing.as_json(
                    {
                        "status": result.status,
                        "answer": self._redact(result.answer or result.clarifying_question),
                        "sql": self._redact(result.sql),
                        "rows": len(result.rows),
                        "error": self._redact(result.error),
                    }
                ),
            )
            if result.status == "failed":
                tracing.mark_error(span, result.error or "failed")
        self._audit(result, ctx, calls)
        log.info(
            "ask finished",
            extra={
                "query_id": str(result.query_id),
                "trace_id": result.trace_id,
                "status": result.status,
                "repairs": result.repairs,
                "usd": result.usage.cost_usd,
                "ms": result.timings_ms["total"],
                "audited": result.audited,
            },
        )
        return result

    def _redact(self, text: str | None) -> str | None:
        return redact(text) if self.settings.audit_redact_pii else text

    def record_external(
        self, result: AskResult, ctx: RequestContext, *, cache_hit: bool = False
    ) -> None:
        """Audit a result produced without the LLM (e.g. an answer-cache hit), so
        every question asked is in the audit trail, not only the ones that cost money."""
        if cache_hit:
            result.timings_ms["cache_hit"] = 1.0
        self._audit(result, ctx, [])

    def _audit(self, result: AskResult, ctx: RequestContext, calls: list[Any]) -> None:
        """Fail open: a broken audit database must not stop the user's answer,
        but it is logged loudly (and the missing rows show up in Grafana)."""
        if self.recorder is None:
            return
        try:
            self.recorder.record(result, ctx, self.info, calls)
            result.audited = True
        except Exception as e:
            log.error(
                "audit write failed",
                extra={"query_id": str(result.query_id), "error": f"{type(e).__name__}: {e}"},
            )

    # ------------------------------------------------------------------ stages
    def _run(self, conv: Conversation, result: AskResult, *, explain: bool, emit: _Emitter) -> None:
        max_attempts = 1 + self.settings.max_repairs
        for n in range(max_attempts):
            emit("status", {"step": "drafting_sql" if n == 0 else "repairing_sql"})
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
            # Hold a database connection only while the SQL runs, not during
            # the LLM calls around it (seconds each): with a pool, holding it
            # would cap concurrent questions at the pool size.
            emit("status", {"step": "running_sql"})
            with self.connect() as conn:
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
        emit.mark("result_ready")
        emit(
            "result",
            {
                "sql": result.sql,
                "columns": list(result.columns),
                "rows": [list(r) for r in result.rows],
                "row_count": len(result.rows),
                "truncated": result.truncated,
                "assumptions": list(result.assumptions),
            },
        )
        if explain:
            emit("status", {"step": "explaining"})
            t = time.perf_counter()
            text, usage = self._explain(result, emit)
            self._timing(result, "llm_explain", t)
            result.usage.add(usage)
            result.answer = _shown(text, "answer")

    def _explain(self, result: AskResult, emit: _Emitter) -> tuple[str, Usage]:
        """LLM call 2. Streamed piece by piece when someone is listening and the
        generator can stream; every piece goes through SafeStream first."""
        args = (result.question, result.sql or "", result.columns, result.rows, result.truncated)
        streamer = getattr(self.generator, "explain_stream", None)
        if not emit.listening or streamer is None:
            text, usage = self.generator.explain(*args)
            if emit.listening:  # a generator that can't stream: the answer in one piece
                emit.mark("answer_first_text")
                emit("answer_delta", {"text": _shown(text, "answer") or ""})
            return text, usage
        safe = SafeStream()

        def on_delta(piece: str) -> None:
            new = safe.feed(piece)
            if new:
                emit.mark("answer_first_text")
                emit("answer_delta", {"text": new})

        def on_restart() -> None:
            safe.restart()
            emit("answer_restart", {})

        text, usage = streamer(*args, on_delta, on_restart)
        rest = safe.finish()
        if rest:
            emit.mark("answer_first_text")
            emit("answer_delta", {"text": rest})
        return text, usage

    def _execute(
        self, conn: psycopg.Connection[Any], sql: str, result: AskResult
    ) -> tuple[Stage | None, str]:
        with tracing.tracer().start_as_current_span("sql.execute") as span:
            span.set_attribute("langfuse.observation.type", "tool")
            span.set_attribute("langfuse.observation.input", self._redact(sql) or "")
            span.set_attribute("db.system.name", "postgresql")
            stage, error = self._execute_inner(conn, sql, result)
            if stage is None:
                span.set_attribute(
                    "langfuse.observation.output",
                    tracing.as_json(
                        {
                            "columns": result.columns,
                            "rows": len(result.rows),
                            "truncated": result.truncated,
                        }
                    ),
                )
            else:
                span.set_attribute("querycraft.rejected_by", stage)
                tracing.mark_error(span, f"{stage}: {self._redact(error)}")
            return stage, error

    def _execute_inner(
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
            result.clarifying_question = _shown(draft.clarifying_question, "clarifying_question")
        else:
            result.status = "refused"
            result.answer = _shown(draft.clarifying_question, "refusal") or (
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
    pools: Pools | None = None,
) -> QueryEngine:
    """Wire the production engine: schema from the live DB, configured LLM as generator.

    With `pools` (the HTTP service) the engine, audit recorder and spend ledger
    borrow pooled connections; without (the CLI) each use opens its own."""
    from pathlib import Path

    from querycraft.catalog import load_catalog
    from querycraft.db import connect
    from querycraft.llm import OpenAICompatibleClient
    from querycraft.semantic import load_examples, load_glossary

    reader_url = settings.require_reader_url()
    reader: Connector = pools.reader.connection if pools else (lambda: connect(reader_url))
    with reader() as conn:
        catalog = load_catalog(conn)
    prompts = PromptBuilder(
        catalog=catalog,
        glossary=load_glossary(Path(glossary_path)),
        examples=load_examples(Path(examples_path)),
    )
    from querycraft.audit import PostgresAuditRecorder
    from querycraft.llm import make_ledger
    from querycraft.runinfo import file_fingerprint

    app = pools.app.connection if pools else None
    recorder: AuditRecorder | None = None
    if settings.app_database_url is not None:
        recorder = PostgresAuditRecorder.from_settings(settings, app)
    else:
        log.warning("APP_DATABASE_URL not set: questions will NOT be recorded in the audit trail")
    return QueryEngine(
        settings,
        prompts,
        generator or OpenAICompatibleClient(settings, ledger=make_ledger(settings, app)),
        connect=reader,
        recorder=recorder,
        glossary_hash=file_fingerprint(glossary_path),
    )


class _Emitter:
    """Sends engine events to the listener, if any, and records when the user
    first had something to look at (timings_ms: result_ready, answer_first_text,
    in ms from the start of the question). A failing listener is logged, never
    allowed to break the answer."""

    def __init__(self, sink: EventSink | None, t0: float, result: AskResult) -> None:
        self._sink, self._t0, self._result = sink, t0, result

    @property
    def listening(self) -> bool:
        return self._sink is not None

    def mark(self, key: str) -> None:
        self._result.timings_ms.setdefault(key, round((time.perf_counter() - self._t0) * 1000, 1))

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        if self._sink is None:
            return
        try:
            self._sink(event, data)
        except Exception as e:
            log.warning("event listener failed", extra={"event": event, "error": repr(e)})
