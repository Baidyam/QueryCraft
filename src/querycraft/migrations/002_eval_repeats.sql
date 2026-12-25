-- Eval runs can ask each question several times (`querycraft eval --repeat N`)
-- to measure consistency, not just one lucky (or unlucky) answer.

ALTER TABLE audit.eval_results ADD COLUMN attempt integer NOT NULL DEFAULT 1;
ALTER TABLE audit.eval_results ADD COLUMN tags text[] NOT NULL DEFAULT '{}';
ALTER TABLE audit.eval_results DROP CONSTRAINT eval_results_pkey;
ALTER TABLE audit.eval_results ADD PRIMARY KEY (run_id, question_id, attempt);

ALTER TABLE audit.eval_runs ADD COLUMN repeats integer NOT NULL DEFAULT 1;
ALTER TABLE audit.eval_runs ADD COLUMN accuracy numeric(6, 4);   -- passed attempts / all attempts
ALTER TABLE audit.eval_runs ADD COLUMN flaky integer NOT NULL DEFAULT 0;  -- questions with mixed results

UPDATE audit.eval_runs SET accuracy = passed::numeric / NULLIF(total, 0) WHERE accuracy IS NULL;
