#!/usr/bin/env bash
# Creates the read-only role used by the text-to-SQL system.
#
# Runs automatically on the first start of the Postgres container
# (docker-entrypoint-initdb.d). The password comes from the READER_PASSWORD
# environment variable, so no secret is ever committed to git.
#
# Safety model (defense in depth):
#   * GRANT SELECT only       -> the role can never modify or drop tables.
#   * REVOKE ALL FROM PUBLIC  -> removes the default TEMP privilege, so no temp
#                                tables can be created to fill the disk.
#   * CONNECTION LIMIT        -> one client cannot exhaust all connections.
#   * Role defaults below     -> read-only + timeouts. These are only DEFAULTS a
#                                session can override with SET, so the
#                                application also enforces them per query
#                                (see querycraft.db.run_readonly_query).
set -euo pipefail

: "${READER_PASSWORD:?READER_PASSWORD must be set}"
: "${POSTGRES_USER:?POSTGRES_USER must be set}"
: "${POSTGRES_DB:?POSTGRES_DB must be set}"
READER_CONNECTION_LIMIT="${READER_CONNECTION_LIMIT:-20}"

psql -v ON_ERROR_STOP=1 \
     --username "$POSTGRES_USER" \
     --dbname "$POSTGRES_DB" \
     -v reader_password="$READER_PASSWORD" \
     -v dbname="$POSTGRES_DB" \
     -v conn_limit="$READER_CONNECTION_LIMIT" <<'EOSQL'
CREATE ROLE text2sql_reader LOGIN PASSWORD :'reader_password' CONNECTION LIMIT :conn_limit;

-- Only explicitly granted roles may connect; nobody gets TEMP by default.
REVOKE ALL ON DATABASE :"dbname" FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

GRANT CONNECT ON DATABASE :"dbname" TO text2sql_reader;
GRANT USAGE ON SCHEMA public TO text2sql_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO text2sql_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO text2sql_reader;

ALTER ROLE text2sql_reader SET default_transaction_read_only = on;
ALTER ROLE text2sql_reader SET statement_timeout = '15s';
ALTER ROLE text2sql_reader SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE text2sql_reader SET search_path = public;
EOSQL
