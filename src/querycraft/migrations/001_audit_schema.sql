-- Audit trail: one row per question, plus every SQL attempt and LLM call.
-- Runs inside the audit database as the admin role (see querycraft.migrate).
-- Privileges: querycraft_app may INSERT and SELECT only (append-only log);
-- grafana_reader may SELECT only; text2sql_reader cannot even connect.

CREATE SCHEMA IF NOT EXISTS audit;

-- Every question asked, whatever the outcome. Never updated by the app.
CREATE TABLE audit.queries (
    id                  uuid PRIMARY KEY,
    trace_id            text,                -- OpenTelemetry / Langfuse trace id
    created_at          timestamptz NOT NULL DEFAULT now(),
    source              text NOT NULL,       -- cli | eval | api
    environment         text NOT NULL,
    user_id             text NOT NULL,
    session_id          text,
    eval_run_id         uuid,                -- set when asked by an eval run
    question            text NOT NULL,
    status              text NOT NULL CHECK (status IN ('answered', 'clarify', 'refused', 'failed')),
    answer              text,
    clarifying_question text,
    final_sql           text,
    error               text,
    columns             jsonb,
    result_preview      jsonb,               -- first AUDIT_RESULT_ROWS rows
    row_count           integer,
    truncated           boolean,
    assumptions         jsonb,
    terms_used          jsonb,
    repairs             integer NOT NULL DEFAULT 0,
    llm_calls           integer NOT NULL DEFAULT 0,
    input_tokens        integer NOT NULL DEFAULT 0,
    cached_tokens       integer NOT NULL DEFAULT 0,
    output_tokens       integer NOT NULL DEFAULT 0,
    cost_usd            numeric(14, 9) NOT NULL DEFAULT 0,
    models              text[] NOT NULL DEFAULT '{}',
    latency_ms          numeric(12, 1),
    timings             jsonb,
    -- What produced the answer, so any row can be reproduced later.
    app_version         text,
    git_sha             text,
    llm_provider        text,
    primary_model       text,
    prompt_hash         text,
    glossary_hash       text
);
CREATE INDEX queries_created_at_idx ON audit.queries (created_at DESC);
CREATE INDEX queries_status_idx ON audit.queries (status, created_at DESC);
CREATE INDEX queries_user_idx ON audit.queries (user_id, created_at DESC);
CREATE INDEX queries_eval_run_idx ON audit.queries (eval_run_id) WHERE eval_run_id IS NOT NULL;

-- Each SQL draft the model produced for a question, and why it was rejected.
CREATE TABLE audit.sql_attempts (
    query_id  uuid NOT NULL REFERENCES audit.queries (id) ON DELETE CASCADE,
    n         integer NOT NULL,              -- 1 = first draft, 2+ = repairs
    sql       text NOT NULL,
    stage     text CHECK (stage IN ('guard', 'cost', 'execute')),  -- NULL = succeeded
    error     text,
    PRIMARY KEY (query_id, n)
);

-- Every HTTP call to an LLM, including calls that failed and were failed over.
CREATE TABLE audit.llm_calls (
    query_id       uuid NOT NULL REFERENCES audit.queries (id) ON DELETE CASCADE,
    n              integer NOT NULL,
    started_at     timestamptz NOT NULL,
    kind           text NOT NULL,            -- sql | answer
    model          text NOT NULL,
    ok             boolean NOT NULL,
    error          text,
    finish_reason  text,
    input_tokens   integer NOT NULL DEFAULT 0,
    cached_tokens  integer NOT NULL DEFAULT 0,
    output_tokens  integer NOT NULL DEFAULT 0,
    cost_usd       numeric(14, 9) NOT NULL DEFAULT 0,
    latency_ms     numeric(12, 1),
    PRIMARY KEY (query_id, n)
);
CREATE INDEX llm_calls_started_at_idx ON audit.llm_calls (started_at DESC);

-- User feedback is its own append-only table, so queries rows stay immutable.
CREATE TABLE audit.feedback (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    query_id    uuid NOT NULL REFERENCES audit.queries (id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    user_id     text NOT NULL,
    rating      smallint NOT NULL CHECK (rating IN (-1, 1)),
    note        text
);
CREATE INDEX feedback_query_idx ON audit.feedback (query_id);

-- One row per eval run (written when the run finishes).
CREATE TABLE audit.eval_runs (
    id               uuid PRIMARY KEY,
    started_at       timestamptz NOT NULL,
    finished_at      timestamptz NOT NULL,
    git_sha          text,
    git_dirty        boolean,
    llm_provider     text,
    primary_model    text,
    prompt_hash      text,
    glossary_hash    text,
    questions_file   text,
    questions_hash   text,
    total            integer NOT NULL,
    passed           integer NOT NULL,
    cost_usd         numeric(14, 9) NOT NULL,
    avg_latency_ms   numeric(12, 1),
    repairs          integer NOT NULL,
    notes            text
);
CREATE INDEX eval_runs_started_at_idx ON audit.eval_runs (started_at DESC);

CREATE TABLE audit.eval_results (
    run_id       uuid NOT NULL REFERENCES audit.eval_runs (id) ON DELETE CASCADE,
    question_id  text NOT NULL,
    difficulty   text,
    passed       boolean NOT NULL,
    status       text NOT NULL,
    query_id     uuid REFERENCES audit.queries (id) ON DELETE SET NULL,
    PRIMARY KEY (run_id, question_id)
);

-- Privileges. Roles are created (with passwords) by querycraft.migrate.
REVOKE ALL ON SCHEMA audit FROM PUBLIC;
GRANT USAGE ON SCHEMA audit TO querycraft_app, grafana_reader;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA audit TO querycraft_app;
GRANT SELECT ON ALL TABLES IN SCHEMA audit TO grafana_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA audit GRANT SELECT, INSERT ON TABLES TO querycraft_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA audit GRANT SELECT ON TABLES TO grafana_reader;
