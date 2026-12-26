"""Audit trail: every question, its SQL attempts and LLM calls, in Postgres.

Write path: QueryEngine.ask() hands each finished AskResult to an AuditRecorder,
which inserts one transaction:
    audit.queries       one row per question (answer, SQL, cost, latency, versions)
    audit.sql_attempts  every SQL draft and why it was rejected
    audit.llm_calls     every model call, including failed and failed-over ones

The app role can only INSERT and SELECT (append-only). Feedback goes to its own
table; deleting old rows (retention) needs the admin role.

Read path: `querycraft history`, `querycraft show <id>` and Grafana.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from querycraft.config import ConfigError, Settings
from querycraft.pools import Connector, as_connector
from querycraft.redact import redact

if TYPE_CHECKING:
    from querycraft.llm import LLMCall
    from querycraft.pipeline import AskResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunInfo:
    """What produced an answer: stored with every row so it can be reproduced."""

    app_version: str
    git_sha: str
    llm_provider: str
    primary_model: str
    prompt_hash: str
    glossary_hash: str


@dataclass(frozen=True)
class RequestContext:
    """Who asked, from where."""

    source: str = "cli"  # cli | eval | api
    user_id: str = "local"
    session_id: str | None = None
    eval_run_id: UUID | None = None


class AuditRecorder(Protocol):
    def record(
        self, result: AskResult, ctx: RequestContext, info: RunInfo, calls: list[LLMCall]
    ) -> None: ...


def _jsonb(value: Any) -> Jsonb:
    return Jsonb(value, dumps=lambda o: json.dumps(o, default=str, ensure_ascii=False))


class PostgresAuditRecorder:
    def __init__(
        self,
        target: str | Connector,
        *,
        environment: str,
        result_rows: int,
        redact_pii: bool,
    ) -> None:
        """`target`: the app-role URL (a connection per write) or a pool's connector."""
        self.connect = as_connector(target)
        self.environment = environment
        self.result_rows = result_rows
        self.redact_pii = redact_pii

    @classmethod
    def from_settings(
        cls, settings: Settings, connector: Connector | None = None
    ) -> PostgresAuditRecorder:
        return cls(
            connector or settings.require_app_url(),
            environment=settings.environment,
            result_rows=settings.audit_result_rows,
            redact_pii=settings.audit_redact_pii,
        )

    def _r(self, text: str | None) -> str | None:
        return redact(text) if self.redact_pii else text

    def record(
        self, result: AskResult, ctx: RequestContext, info: RunInfo, calls: list[LLMCall]
    ) -> None:
        u = result.usage
        query_row = {
            "id": result.query_id,
            "trace_id": result.trace_id,
            "created_at": result.started_at,
            "source": ctx.source,
            "environment": self.environment,
            "user_id": ctx.user_id,
            "session_id": ctx.session_id,
            "eval_run_id": ctx.eval_run_id,
            "question": self._r(result.question),
            "status": result.status,
            "answer": self._r(result.answer),
            "clarifying_question": self._r(result.clarifying_question),
            "final_sql": self._r(result.sql),
            "error": self._r(result.error),
            "columns": _jsonb(result.columns) if result.columns else None,
            "result_preview": _jsonb([list(r) for r in result.rows[: self.result_rows]])
            if result.columns
            else None,
            "row_count": len(result.rows) if result.columns else None,
            "truncated": result.truncated if result.columns else None,
            "assumptions": _jsonb([self._r(a) for a in result.assumptions]),
            "terms_used": _jsonb(result.terms_used),
            "repairs": result.repairs,
            "llm_calls": u.calls,
            "input_tokens": u.input_tokens,
            "cached_tokens": u.cache_read_tokens,
            "output_tokens": u.output_tokens,
            "cost_usd": u.cost_usd,
            "models": u.models,
            "latency_ms": result.timings_ms.get("total"),
            "timings": _jsonb(result.timings_ms),
            "app_version": info.app_version,
            "git_sha": info.git_sha,
            "llm_provider": info.llm_provider,
            "primary_model": info.primary_model,
            "prompt_hash": info.prompt_hash,
            "glossary_hash": info.glossary_hash,
        }
        cols = ", ".join(query_row)
        params = ", ".join(f"%({k})s" for k in query_row)
        with self.connect() as conn, conn.transaction():
            conn.execute(f"INSERT INTO audit.queries ({cols}) VALUES ({params})", query_row)
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO audit.sql_attempts (query_id, n, sql, stage, error)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    [
                        (result.query_id, n, self._r(a.sql), a.stage, self._r(a.error))
                        for n, a in enumerate(result.attempts, start=1)
                    ],
                )
                cur.executemany(
                    "INSERT INTO audit.llm_calls (query_id, n, started_at, kind, model, ok,"
                    " error, finish_reason, input_tokens, cached_tokens, output_tokens,"
                    " cost_usd, latency_ms)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            result.query_id,
                            n,
                            c.started_at,
                            c.kind,
                            c.model,
                            c.ok,
                            self._r(c.error),
                            c.finish_reason,
                            c.input_tokens,
                            c.cached_tokens,
                            c.output_tokens,
                            c.cost_usd,
                            c.latency_ms,
                        )
                        for n, c in enumerate(calls, start=1)
                    ],
                )


# --------------------------------------------------------------------- read side
def recent_queries(
    url: str, *, limit: int = 20, status: str | None = None, user_id: str | None = None
) -> list[dict[str, Any]]:
    where, params = [], []
    if status:
        where.append("status = %s")
        params.append(status)
    if user_id:
        where.append("user_id = %s")
        params.append(user_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with psycopg.connect(url, row_factory=dict_row, connect_timeout=5) as conn:
        return conn.execute(
            "SELECT id, created_at, source, user_id, status, repairs, cost_usd, latency_ms,"
            f" question FROM audit.queries {clause} ORDER BY created_at DESC LIMIT %s",
            [*params, limit],
        ).fetchall()


def get_query(target: str | Connector, query_id: str) -> dict[str, Any] | None:
    """Full record for one question. Accepts a unique id prefix (like git)."""
    # Row factory on the cursor, not the connection: a pooled connection is
    # shared, and changing it there would leak into the next borrower.
    with as_connector(target)() as c, c.cursor(row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT * FROM audit.queries WHERE id::text LIKE %s ORDER BY created_at DESC LIMIT 2",
            (query_id.lower().strip() + "%",),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise ConfigError(f"id prefix '{query_id}' is ambiguous; give more characters")
        q = rows[0]
        q["attempts"] = conn.execute(
            "SELECT n, sql, stage, error FROM audit.sql_attempts WHERE query_id = %s ORDER BY n",
            (q["id"],),
        ).fetchall()
        q["calls"] = conn.execute(
            "SELECT n, started_at, kind, model, ok, error, finish_reason, input_tokens,"
            " cached_tokens, output_tokens, cost_usd, latency_ms"
            " FROM audit.llm_calls WHERE query_id = %s ORDER BY n",
            (q["id"],),
        ).fetchall()
        q["feedback"] = conn.execute(
            "SELECT created_at, user_id, rating, note FROM audit.feedback"
            " WHERE query_id = %s ORDER BY created_at",
            (q["id"],),
        ).fetchall()
        return q


def add_feedback(
    target: str | Connector, query_id: str, *, user_id: str, rating: int, note: str | None
) -> UUID:
    q = get_query(target, query_id)
    if q is None:
        raise ConfigError(f"no question with id '{query_id}'")
    with as_connector(target)() as conn:
        conn.execute(
            "INSERT INTO audit.feedback (query_id, user_id, rating, note) VALUES (%s, %s, %s, %s)",
            (q["id"], user_id, rating, note),
        )
    return UUID(str(q["id"]))


@dataclass(frozen=True)
class PruneResult:
    cutoff: datetime
    deleted: int
    batches: int
    dry_run: bool


RETENTION_JOB = "audit-retention"


def prune(
    settings: Settings, days: int, *, batch_size: int = 5_000, dry_run: bool = False
) -> PruneResult:
    """Delete questions older than `days`; their attempts, LLM calls and feedback
    cascade. Admin role only: the app role cannot delete.

    Deletes in batches, each its own short transaction, so a large backlog
    never holds locks or one huge WAL burst. The cutoff is fixed at the start,
    so the loop ends even while new rows arrive. Every run, failed ones too, is
    recorded in audit.maintenance_runs (an alert fires if none succeeds for
    two days). Eval runs and the spend ledger are kept: the budget is the sum
    of the ledger, so deleting rows would hand back spent money.
    """
    audit_db = conninfo_to_dict(settings.require_app_url()).get("dbname")
    url = make_conninfo(settings.require_admin_url(), dbname=audit_db)
    started = datetime.now(UTC)
    cutoff = started - timedelta(days=days)
    deleted = batches = 0
    with psycopg.connect(url, autocommit=True, connect_timeout=10) as conn:
        try:
            if dry_run:
                row = conn.execute(
                    "SELECT count(*) FROM audit.queries WHERE created_at < %s", (cutoff,)
                ).fetchone()
                deleted = int(row[0]) if row else 0
            else:
                while True:
                    cur = conn.execute(
                        "DELETE FROM audit.queries WHERE id IN (SELECT id FROM audit.queries"
                        " WHERE created_at < %s ORDER BY created_at LIMIT %s)",
                        (cutoff, batch_size),
                    )
                    if cur.rowcount <= 0:
                        break
                    deleted += cur.rowcount
                    batches += 1
        except psycopg.Error as e:
            _record_run(conn, started, cutoff, deleted, dry_run, error=str(e).strip())
            raise
        _record_run(conn, started, cutoff, deleted, dry_run, error=None)
    return PruneResult(cutoff=cutoff, deleted=deleted, batches=batches, dry_run=dry_run)


def _record_run(
    conn: psycopg.Connection[Any],
    started: datetime,
    cutoff: datetime,
    deleted: int,
    dry_run: bool,
    *,
    error: str | None,
) -> None:
    try:
        conn.execute(
            "INSERT INTO audit.maintenance_runs (job, started_at, cutoff, deleted, dry_run, ok,"
            " error) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (RETENTION_JOB, started, cutoff, deleted, dry_run, error is None, error),
        )
    except psycopg.Error:
        log.exception("could not record maintenance run", extra={"job": RETENTION_JOB})


# --------------------------------------------------------------------- eval runs
def record_eval_run(url: str, run: dict[str, Any], results: list[dict[str, Any]]) -> None:
    row = {
        "repeats": 1,
        "accuracy": None,
        "flaky": 0,
        **{k: v for k, v in run.items() if not isinstance(v, dict | list) or k == "subset"},
    }
    with psycopg.connect(url, connect_timeout=5) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO audit.eval_runs (id, started_at, finished_at, git_sha, git_dirty,"
            " llm_provider, primary_model, prompt_hash, glossary_hash, questions_file,"
            " questions_hash, total, passed, cost_usd, avg_latency_ms, repairs, notes,"
            " repeats, accuracy, flaky)"
            " VALUES (%(id)s, %(started_at)s, %(finished_at)s, %(git_sha)s, %(git_dirty)s,"
            " %(llm_provider)s, %(primary_model)s, %(prompt_hash)s, %(glossary_hash)s,"
            " %(questions_file)s, %(questions_hash)s, %(total)s, %(passed)s, %(cost_usd)s,"
            " %(avg_latency_ms)s, %(repairs)s, %(notes)s, %(repeats)s, %(accuracy)s, %(flaky)s)",
            row,
        )
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO audit.eval_results (run_id, question_id, attempt, difficulty,"
                " tags, passed, status, query_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        run["id"],
                        r["id"],
                        r.get("attempt", 1),
                        r["difficulty"],
                        r.get("tags", []),
                        r["passed"],
                        r["status"],
                        r["query_id"],
                    )
                    for r in results
                ],
            )


def now_utc() -> datetime:
    return datetime.now(UTC)
