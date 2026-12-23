-- Read-only role used by the text-to-SQL system. This is your first safety layer:
-- even if the model generates DROP/DELETE, the database itself refuses.
-- Change the password before deploying anywhere public.
CREATE ROLE text2sql_reader LOGIN PASSWORD 'reader_pw';
GRANT CONNECT ON DATABASE olist TO text2sql_reader;
GRANT USAGE ON SCHEMA public TO text2sql_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO text2sql_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO text2sql_reader;

ALTER ROLE text2sql_reader SET default_transaction_read_only = on;
ALTER ROLE text2sql_reader SET statement_timeout = '15s';   -- kills runaway queries
ALTER ROLE text2sql_reader SET idle_in_transaction_session_timeout = '30s';
