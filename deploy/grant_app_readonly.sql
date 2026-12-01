-- Read-only Postgres access for the lakebase-mcp-server app's service principal.
--
-- Prerequisite: register the service principal as an OAuth identity role on the
-- branch (a plain SQL CREATE ROLE cannot log in with OAuth):
--   databricks postgres create-role projects/<project>/branches/<branch> \
--     --role-id sp-lakebase-mcp-server \
--     --json '{"spec":{"identity_type":"SERVICE_PRINCIPAL","postgres_role":"<APP_SP_CLIENT_ID>","auth_method":"LAKEBASE_OAUTH_V1"}}'
--
-- Then run this file as the database owner (Lakebase SQL editor or psql), after
-- replacing <APP_SP_CLIENT_ID> with the app's service principal client id
-- (`databricks apps get lakebase-mcp-server` -> service_principal_client_id).
-- It grants read access to the schemas the current user owns, including tables
-- created there later.

GRANT CONNECT ON DATABASE databricks_postgres TO "<APP_SP_CLIENT_ID>";

DO $$
DECLARE
    sp   text := '<APP_SP_CLIENT_ID>';
    s    text;
BEGIN
    FOR s IN
        SELECT nspname FROM pg_namespace
        WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
          AND pg_get_userbyid(nspowner) = current_user
    LOOP
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, sp);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', s, sp);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I', s, sp);
    END LOOP;
END $$;

-- Query text for lakebase_list_slow_queries (other roles' statements). Optional:
-- needs a grantor with ADMIN on pg_read_all_stats.
GRANT pg_read_all_stats TO "<APP_SP_CLIENT_ID>";
