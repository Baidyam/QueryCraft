-- LLM spend ledger shared by every process (Phase D).
--
-- The JSON spend file works for one process on one machine. With several API
-- instances, each would keep its own total and the budget would be multiplied
-- by the number of instances. Here every LLM call is one appended row and the
-- total is a SUM, so concurrent writers never overwrite each other (no
-- read-modify-write) and every instance sees the same total.
--
-- Append-only by privilege, like the audit trail: the service role can INSERT
-- and SELECT but not UPDATE or DELETE, so a compromised service cannot reset
-- its own spend. To allow more spending, raise LLM_BUDGET_USD.

CREATE SCHEMA billing;

CREATE TABLE billing.llm_spend (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    model     text NOT NULL,
    calls     integer NOT NULL DEFAULT 1 CHECK (calls >= 0),
    cost_usd  numeric(14, 9) NOT NULL CHECK (cost_usd >= 0),
    source    text NOT NULL DEFAULT 'llm'   -- 'llm' for a call, 'import:<file>' for carried-over totals
);

CREATE INDEX llm_spend_at ON billing.llm_spend (at);

REVOKE ALL ON SCHEMA billing FROM PUBLIC;
GRANT USAGE ON SCHEMA billing TO querycraft_app, grafana_reader;
GRANT SELECT, INSERT ON billing.llm_spend TO querycraft_app;
GRANT SELECT ON billing.llm_spend TO grafana_reader;  -- spend dashboards
