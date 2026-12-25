-- API keys for the HTTP service (Phase D).
--
-- Only a SHA-256 hash of each key is stored: keys are 256-bit random tokens, so
-- a fast hash is safe (no dictionary to attack), and a database leak does not
-- leak usable keys. The plaintext is shown once, when the admin creates it.
--
-- Least privilege: the admin role creates and revokes keys
-- (`querycraft keys ...`). The service role can only read them, so a
-- compromised service cannot mint keys or un-revoke one. Revocation is an
-- INSERT into its own table: key history stays append-only, like the audit trail.

CREATE SCHEMA auth;

CREATE TABLE auth.api_keys (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prefix            text NOT NULL UNIQUE,        -- first characters, to identify a key in logs and the CLI
    key_hash          text NOT NULL UNIQUE,        -- sha256 hex of the full key
    user_id           text NOT NULL,               -- recorded as audit.queries.user_id
    name              text NOT NULL,               -- what the key is for ("laptop", "demo UI")
    rate_per_minute   integer NOT NULL DEFAULT 20 CHECK (rate_per_minute > 0),
    daily_budget_usd  numeric(10, 4) NOT NULL DEFAULT 0.50 CHECK (daily_budget_usd >= 0),
    created_at        timestamptz NOT NULL DEFAULT now(),
    expires_at        timestamptz
);

CREATE TABLE auth.api_key_revocations (
    key_id      uuid PRIMARY KEY REFERENCES auth.api_keys (id),
    revoked_at  timestamptz NOT NULL DEFAULT now(),
    reason      text
);

REVOKE ALL ON SCHEMA auth FROM PUBLIC;
GRANT USAGE ON SCHEMA auth TO querycraft_app;
GRANT SELECT ON auth.api_keys, auth.api_key_revocations TO querycraft_app;
-- grafana_reader gets nothing here: key hashes are not dashboard data.
