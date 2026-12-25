"""Create the audit database, its roles and tables (versioned migrations).

    querycraft db migrate     (admin connection; safe to run any number of times)

Layout:
  * A separate database (named in APP_DATABASE_URL, e.g. `querycraft_audit`),
    so the read-only text-to-SQL role cannot even connect to the audit trail:
    a model-written query can never read other people's questions.
  * querycraft_app  - INSERT + SELECT only: the audit log is append-only.
  * grafana_reader  - SELECT only, read-only by default: dashboards and alerts.
  * Migrations are numbered SQL files in querycraft/migrations, applied in
    order inside a transaction and recorded in public.schema_migrations.
"""

from __future__ import annotations

import logging
from importlib import resources

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from querycraft.config import ConfigError, Settings

log = logging.getLogger(__name__)

APP_ROLE = "querycraft_app"
GRAFANA_ROLE = "grafana_reader"
_LOCK_ID = 7_418_202_601  # pg_advisory_xact_lock key: one migrate at a time


def migration_files() -> list[tuple[int, str, str]]:
    """(version, name, sql) for every migration, sorted by version."""
    out = []
    for f in resources.files("querycraft.migrations").iterdir():
        if f.name.endswith(".sql"):
            version = int(f.name.split("_", 1)[0])
            out.append((version, f.name, f.read_text(encoding="utf-8")))
    return sorted(out)


def _ensure_role(cur: psycopg.Cursor[object], role: str, password: str, limit: int) -> None:
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
    verb = "ALTER" if cur.fetchone() else "CREATE"
    cur.execute(
        sql.SQL("{} ROLE {} LOGIN PASSWORD {} CONNECTION LIMIT {}").format(
            sql.SQL(verb), sql.Identifier(role), sql.Literal(password), sql.Literal(limit)
        )
    )


def audit_admin_url(settings: Settings) -> str:
    """Admin connection to the audit database (for key management and pruning)."""
    audit_db = str(conninfo_to_dict(settings.require_app_url()).get("dbname") or "")
    if not audit_db:
        raise ConfigError("APP_DATABASE_URL must name a database, e.g. .../querycraft_audit")
    return make_conninfo(settings.require_admin_url(), dbname=audit_db)


def migrate(settings: Settings) -> list[str]:
    """Apply pending migrations. Returns the names of the files applied."""
    admin_url = settings.require_admin_url()
    audit_db = str(conninfo_to_dict(settings.require_app_url()).get("dbname") or "")
    if not audit_db:
        raise ConfigError("APP_DATABASE_URL must name a database, e.g. .../querycraft_audit")
    if settings.app_db_password is None or settings.grafana_db_password is None:
        raise ConfigError("APP_DB_PASSWORD and GRAFANA_DB_PASSWORD must be set (see .env.example)")
    app_pw = settings.app_db_password.get_secret_value()
    grafana_pw = settings.grafana_db_password.get_secret_value()

    # Roles and the database: cluster-level, CREATE DATABASE cannot run in a transaction.
    with psycopg.connect(admin_url, autocommit=True) as conn, conn.cursor() as cur:
        _ensure_role(cur, APP_ROLE, app_pw, 20)
        _ensure_role(cur, GRAFANA_ROLE, grafana_pw, 5)
        cur.execute(
            sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(
                sql.Identifier(GRAFANA_ROLE)
            )
        )
        cur.execute(
            sql.SQL("ALTER ROLE {} SET statement_timeout = '10s'").format(
                sql.Identifier(GRAFANA_ROLE)
            )
        )
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (audit_db,))
        if not cur.fetchone():
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(audit_db)))
            log.info("created audit database", extra={"database": audit_db})
        db = sql.Identifier(audit_db)
        cur.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
        cur.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(
                db, sql.Identifier(APP_ROLE), sql.Identifier(GRAFANA_ROLE)
            )
        )

    applied: list[str] = []
    with psycopg.connect(make_conninfo(admin_url, dbname=audit_db)) as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations ("
            " version integer PRIMARY KEY, name text NOT NULL,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.execute("REVOKE ALL ON public.schema_migrations FROM PUBLIC")
        done = {r[0] for r in conn.execute("SELECT version FROM public.schema_migrations")}
        for version, name, body in migration_files():
            if version in done:
                continue
            conn.execute(body.encode())
            conn.execute(
                "INSERT INTO public.schema_migrations (version, name) VALUES (%s, %s)",
                (version, name),
            )
            applied.append(name)
            log.info("applied migration", extra={"migration": name})
    return applied
