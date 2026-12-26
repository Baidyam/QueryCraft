-- Record of every maintenance job run (retention for now).
--
-- A retention job that silently stops running is a privacy incident that
-- nobody notices: old questions just stay. Each run appends a row here, and a
-- Grafana alert fires when the newest successful run is older than two days.
--
-- Written by the admin role (the job's role); the app role has no access;
-- Grafana reads it for the alert.

CREATE TABLE audit.maintenance_runs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job          text NOT NULL,                 -- 'audit-retention'
    started_at   timestamptz NOT NULL,
    finished_at  timestamptz NOT NULL DEFAULT now(),
    cutoff       timestamptz,                   -- rows older than this were deleted
    deleted      bigint NOT NULL DEFAULT 0,
    dry_run      boolean NOT NULL DEFAULT false,
    ok           boolean NOT NULL,
    error        text
);

CREATE INDEX maintenance_runs_job_idx ON audit.maintenance_runs (job, finished_at DESC);

-- The schema's default privileges give the app role INSERT on new tables;
-- take it back, or the service could record fake "retention ran" rows.
REVOKE ALL ON audit.maintenance_runs FROM querycraft_app;
GRANT SELECT ON audit.maintenance_runs TO grafana_reader;
