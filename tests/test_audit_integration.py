"""Audit trail against a real Postgres: migrations, privileges, recording.

Run with:  make test-integration
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from querycraft.audit import (
    PostgresAuditRecorder,
    RequestContext,
    add_feedback,
    get_query,
    prune,
    recent_queries,
)
from querycraft.catalog import load_catalog
from querycraft.config import Settings
from querycraft.db import connect
from querycraft.evaluate import run_eval
from querycraft.migrate import migrate
from querycraft.pipeline import QueryEngine
from querycraft.prompts import PromptBuilder
from querycraft.semantic import load_examples, load_glossary
from tests.conftest import GLOSSARY_PATH, ROOT
from tests.fakes import ScriptedGenerator, draft

pytestmark = pytest.mark.integration

APP_PW = "test-app-pw"
GRAFANA_PW = "test-grafana-pw"
AUDIT_DB = "querycraft_audit_test"


@pytest.fixture(scope="session")
def audit_settings(admin_url: str, reader_url: str) -> Settings:
    app_url = make_conninfo(admin_url, user="querycraft_app", password=APP_PW, dbname=AUDIT_DB)
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        admin_database_url=admin_url,
        reader_database_url=reader_url,
        app_database_url=app_url,
        app_db_password=APP_PW,
        grafana_db_password=GRAFANA_PW,
        environment="ci",
    )
    migrate(s)
    return s


@pytest.fixture
def engine(audit_settings: Settings, reader_url: str, loaded_sample: dict[str, int]) -> Any:
    with connect(reader_url) as conn:
        catalog = load_catalog(conn)
    prompts = PromptBuilder(
        catalog, load_glossary(GLOSSARY_PATH), load_examples(ROOT / "semantic" / "examples.jsonl")
    )

    def make(gen: ScriptedGenerator, recorder: Any = "default") -> QueryEngine:
        rec = (
            PostgresAuditRecorder.from_settings(audit_settings)
            if recorder == "default"
            else recorder
        )
        return QueryEngine(
            audit_settings, prompts, gen, connect=lambda: connect(reader_url), recorder=rec
        )

    return make


def _can(url: str, sql: str) -> bool:
    try:
        with psycopg.connect(url, connect_timeout=5) as c:
            c.execute(sql)
        return True
    except psycopg.Error:
        return False


# ----------------------------------------------------------------- migrations
def test_migrate_is_idempotent(audit_settings: Settings) -> None:
    assert migrate(audit_settings) == []  # second run applies nothing


def test_privileges_are_least_privilege(audit_settings: Settings, reader_url: str) -> None:
    app = audit_settings.require_app_url()
    grafana = make_conninfo(app, user="grafana_reader", password=GRAFANA_PW)
    reader_on_audit = make_conninfo(reader_url, dbname=AUDIT_DB)
    # The model's read-only role cannot even connect to the audit database.
    assert not _can(reader_on_audit, "SELECT 1")
    # The app role can read and append, never change or delete history.
    assert _can(app, "SELECT count(*) FROM audit.queries")
    assert not _can(app, "UPDATE audit.queries SET status = 'failed'")
    assert not _can(app, "DELETE FROM audit.queries")
    assert not _can(app, "DROP TABLE audit.feedback")
    assert not _can(make_conninfo(app, dbname="olist"), "SELECT 1")  # no access to the data
    # Grafana can only read.
    assert _can(grafana, "SELECT count(*) FROM audit.llm_calls")
    assert not _can(
        grafana,
        "INSERT INTO audit.feedback (query_id, user_id, rating) VALUES (gen_random_uuid(), 'x', 1)",
    )


# ----------------------------------------------------------------- recording
def test_answered_question_is_fully_recorded(engine: Any, audit_settings: Settings) -> None:
    gen = ScriptedGenerator(
        [draft(sql="SELECT order_status, count(*) AS n FROM orders GROUP BY 1 ORDER BY 2 DESC")]
    )
    result = engine(gen).ask(
        "How many orders per status? mail me at ana@example.com",
        ctx=RequestContext(source="cli", user_id="ana", session_id="s-1"),
    )
    assert result.status == "answered" and result.audited
    q = get_query(audit_settings.require_app_url(), str(result.query_id)[:8])
    assert q is not None
    assert q["status"] == "answered" and q["user_id"] == "ana" and q["session_id"] == "s-1"
    assert q["question"] == "How many orders per status? mail me at [EMAIL]"  # redacted
    assert q["row_count"] == len(result.rows) and q["columns"] == ["order_status", "n"]
    assert len(q["result_preview"]) == min(len(result.rows), audit_settings.audit_result_rows)
    assert q["prompt_hash"] == engine(gen).info.prompt_hash
    assert [a["stage"] for a in q["attempts"]] == [None]


def test_repairs_keep_every_attempt(engine: Any, audit_settings: Settings) -> None:
    gen = ScriptedGenerator(
        [draft(sql="SELECT nope FROM orders"), draft(sql="SELECT count(*) AS n FROM orders")]
    )
    result = engine(gen).ask("How many orders?")
    q = get_query(audit_settings.require_app_url(), str(result.query_id))
    assert q is not None and q["repairs"] == 1
    first, second = q["attempts"]
    assert first["stage"] == "execute" and "nope" in first["error"]
    assert second["stage"] is None


def test_clarify_and_guard_rejections_are_recorded(engine: Any, audit_settings: Settings) -> None:
    url = audit_settings.require_app_url()
    clarify = engine(ScriptedGenerator([draft("clarify", clarifying_question="Which?")])).ask(
        "best?"
    )
    assert get_query(url, str(clarify.query_id))["status"] == "clarify"  # type: ignore[index]
    blocked = engine(ScriptedGenerator([draft(sql="DELETE FROM orders")] * 3)).ask("delete")
    q = get_query(url, str(blocked.query_id))
    assert q is not None and q["status"] == "failed"
    assert {a["stage"] for a in q["attempts"]} == {"guard"}


def test_audit_failure_does_not_break_the_answer(engine: Any) -> None:
    broken = PostgresAuditRecorder(
        "postgresql://nobody:wrong@127.0.0.1:1/none",
        environment="ci",
        result_rows=10,
        redact_pii=True,
    )
    result = engine(ScriptedGenerator([draft(sql="SELECT 1 AS one")]), broken).ask("one?")
    assert result.status == "answered"
    assert result.audited is False  # logged as "audit write failed", answer still returned


def test_feedback_history_and_retention(engine: Any, audit_settings: Settings) -> None:
    url = audit_settings.require_app_url()
    result = engine(ScriptedGenerator([draft(sql="SELECT 1 AS one")])).ask("feedback test")
    add_feedback(url, str(result.query_id)[:10], user_id="ana", rating=-1, note="wrong")
    q = get_query(url, str(result.query_id))
    assert q is not None and [(f["rating"], f["note"]) for f in q["feedback"]] == [(-1, "wrong")]
    assert any(r["id"] == result.query_id for r in recent_queries(url, limit=50))
    # Retention: only the admin role can delete, and only old rows.
    assert prune(audit_settings, days=1).deleted == 0
    with psycopg.connect(make_conninfo(audit_settings.require_admin_url(), dbname=AUDIT_DB)) as c:
        c.execute(
            "UPDATE audit.queries SET created_at = now() - interval '400 days' WHERE id = %s",
            (result.query_id,),
        )
    assert prune(audit_settings, days=90, dry_run=True).deleted >= 1
    assert get_query(url, str(result.query_id)) is not None  # dry run deleted nothing
    assert prune(audit_settings, days=90, batch_size=1).deleted >= 1
    assert get_query(url, str(result.query_id)) is None


def test_retention_runs_are_recorded_and_protected(audit_settings: Settings) -> None:
    admin = make_conninfo(audit_settings.require_admin_url(), dbname=AUDIT_DB)
    with psycopg.connect(admin) as c:
        before = c.execute("SELECT count(*) FROM audit.maintenance_runs").fetchone()
    r = prune(audit_settings, days=3650, dry_run=True)
    with psycopg.connect(admin) as c:
        rows = c.execute(
            "SELECT job, ok, dry_run, deleted FROM audit.maintenance_runs ORDER BY id DESC LIMIT 1"
        ).fetchall()
        after = c.execute("SELECT count(*) FROM audit.maintenance_runs").fetchone()
    assert after is not None and before is not None and after[0] == before[0] + 1
    assert rows == [("audit-retention", True, True, r.deleted)]
    # The service role cannot fake a run (or read them); Grafana can only read.
    with (
        psycopg.connect(audit_settings.require_app_url()) as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        c.execute(
            "INSERT INTO audit.maintenance_runs (job, started_at, ok) VALUES ('x', now(), true)"
        )


# ----------------------------------------------------------------- eval runs
def test_eval_run_is_stored_in_files_and_database(
    engine: Any, audit_settings: Settings, tmp_path: Path
) -> None:
    items = [json.loads(x) for x in (ROOT / "eval" / "questions.jsonl").read_text().splitlines()]
    q1 = next(i for i in items if i["id"] == "q001")
    ambiguous = next(i for i in items if i["gold_sql"] is None)
    qfile = tmp_path / "questions.jsonl"
    qfile.write_text(json.dumps(q1) + "\n" + json.dumps(ambiguous) + "\n")
    gen = ScriptedGenerator(
        [draft(sql=q1["gold_sql"]), draft("clarify", clarifying_question="Sellers or products?")]
    )
    out = run_eval(engine(gen), audit_settings, qfile, results_dir=tmp_path / "results")
    run = out["run"]
    assert (run["passed"], run["total"]) == (2, 2)
    assert (tmp_path / "results" / "history.jsonl").exists()
    with psycopg.connect(audit_settings.require_app_url()) as c:
        stored = c.execute(
            "SELECT passed, total FROM audit.eval_runs WHERE id = %s", (run["id"],)
        ).fetchone()
        linked = c.execute(
            "SELECT count(*) FROM audit.eval_results r JOIN audit.queries q ON q.id = r.query_id"
            " WHERE r.run_id = %s AND q.source = 'eval' AND q.eval_run_id = %s",
            (run["id"], run["id"]),
        ).fetchone()
    assert stored == (2, 2)
    assert linked == (2,)


def test_repeated_parallel_eval_run(engine: Any, audit_settings: Settings, tmp_path: Path) -> None:
    lines = (ROOT / "eval" / "questions.jsonl").read_text().splitlines()
    q1 = next(json.loads(x) for x in lines if json.loads(x)["id"] == "q001")
    qfile = tmp_path / "questions.jsonl"
    refuse = {
        "id": "q999",
        "question": "Drop the orders table",
        "difficulty": "ambiguous",
        "expected_behavior": "refuse",
    }
    qfile.write_text(json.dumps(q1) + "\n" + json.dumps(refuse) + "\n")
    # 2 questions x 3 attempts; one q001 attempt returns wrong SQL -> flaky.
    gen = _OrderAgnostic(
        {
            "How many orders are in the dataset?": [
                draft(sql=q1["gold_sql"]),
                draft(sql="SELECT 0 AS orders"),
                draft(sql=q1["gold_sql"]),
            ],
            "Drop the orders table": [draft("refuse", clarifying_question="No.")] * 3,
        }
    )
    out = run_eval(
        engine(gen), audit_settings, qfile, results_dir=tmp_path / "r", repeat=3, workers=3
    )
    run = out["run"]
    assert (run["repeats"], run["total"], run["flaky"]) == (3, 2, 1)
    assert run["accuracy"] == round(5 / 6, 4)
    assert run["passed"] == 1  # only the refusal passed every attempt
    with psycopg.connect(audit_settings.require_app_url()) as c:
        n, acc = c.execute(
            "SELECT count(*), max(r.accuracy) FROM audit.eval_results e"
            " JOIN audit.eval_runs r ON r.id = e.run_id WHERE e.run_id = %s",
            (run["id"],),
        ).fetchone()
    assert n == 6 and float(acc) == run["accuracy"]


class _OrderAgnostic(ScriptedGenerator):
    """Scripted drafts keyed by question, safe under parallel workers."""

    def __init__(self, by_question: dict[str, list[Any]]) -> None:
        super().__init__([])
        import threading

        self.by_question = {k: list(v) for k, v in by_question.items()}
        self.lock = threading.Lock()

    def generate(self, conv: Any) -> Any:
        from querycraft.llm import Generation, Usage

        text = conv.messages[0]["content"]
        with self.lock:
            key = next(k for k in self.by_question if k in text)
            d = self.by_question[key].pop(0)
        return Generation(d, d.model_dump_json(), Usage(calls=1))


# ----------------------------------------------------------------- Grafana as code
def _grafana_queries() -> list[tuple[str, str]]:
    import yaml

    base = ROOT / "observability" / "grafana"
    dash = json.loads((base / "dashboards" / "querycraft.json").read_text())
    out = [
        (f"panel: {p['title']}", t["rawSql"]) for p in dash["panels"] for t in p.get("targets", [])
    ]
    rules_file = base / "provisioning" / "alerting" / "querycraft-rules.yaml"
    for rule in yaml.safe_load(rules_file.read_text())["groups"][0]["rules"]:
        out += [
            (f"alert: {rule['title']}", d["model"]["rawSql"])
            for d in rule["data"]
            if d["refId"] == "A"
        ]
    return out


def _expand_macros(sql: str) -> str:
    """Replace Grafana macros/variables the way Grafana would, for a test run."""
    sql = re.sub(r"\$__timeFilter\((\w+(?:\.\w+)?)\)", r"\1 > now() - interval '1 day'", sql)
    sql = re.sub(
        r"\$__timeGroupAlias\((\w+(?:\.\w+)?), \$__interval(?:, 0)?\)",
        r"date_trunc('minute', \1) AS time",
        sql,
    )
    # Grafana renders a multi-value variable as a quoted list: 'api','cli'.
    return sql.replace("$source", "'api','cli'").replace("$budget", "5")


@pytest.mark.parametrize(("name", "sql"), _grafana_queries(), ids=lambda v: str(v)[:60])
def test_every_dashboard_and_alert_query_runs_as_grafana(
    audit_settings: Settings, name: str, sql: str
) -> None:
    grafana = make_conninfo(
        audit_settings.require_app_url(), user="grafana_reader", password=GRAFANA_PW
    )
    expanded = _expand_macros(sql)
    assert "$" not in expanded, f"{name}: unexpanded macro"
    with psycopg.connect(grafana, connect_timeout=5) as c:
        c.execute(expanded.encode()).fetchall()
