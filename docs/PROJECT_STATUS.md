# Project status

As of 2026-12-01: **v0.6.2**, code at commit `0400b89`, identical on the public repo and its private mirror. It is deployed as the Databricks App `lakebase-mcp-server` (RUNNING, read-only profiles).

## Version history

| Version | Commits | What changed |
|---|---|---|
| v0.4.0 | `c27f64f` | Data API tools, role management, credential generation |
| v0.5.0 | `56b3a74` | End-to-end observability: latency metrics, slow operations, error rates |
| v0.6.0 | `8c0098d` … `4e64dff` | Security fix for stacked statements and hidden writes on read paths. PR #1 merged (identifier quoting, retry fix), plus follow-ups: replica-fallback connection leak, `pyyaml` added to `requirements.txt`. PR #2 merged (query optimization tools), plus follow-ups: primary-only statistics with the counter window reported, `pg_read_all_stats` hint |
| v0.6.1 | `4ca253c` | HTTP transport fixed: `/mcp` had returned 404, then 500 "Task group is not initialized", and every session crashed on the lifespan signature. `mcp` pinned below 2. Binds `DATABRICKS_APP_PORT` |
| v0.6.2 | `7ce7f05` … `0400b89` | All REST tools moved to the public Lakebase API (`WorkspaceClient().postgres`); the old `/api/2.0/lakebase/...` paths return 404. Tools with no API were removed (60 tools remain). The app mints OAuth credentials for its service principal. Read-only tool and SQL profiles in `app.yaml`. Governance denials now reach clients. Data API client close bug fixed |

## Pull requests

| PR | Outcome |
|---|---|
| #1 Critical bug fixes | Merged, with follow-up fixes |
| #2 Query optimization tools | Merged, with follow-up fixes |
| #3 Compute lifecycle and recovery | Closed. It called endpoints and fields that do not exist; the comment on the PR maps each one to the real API |

## Removed in v0.6.2 (no Lakebase API exists)
- `lakebase_rotate_credentials`
- `lakebase_list_credentials`
- `lakebase_get_compute_metrics`
- `lakebase_restart_compute`
- `lakebase_list_synced_tables`

## Verification (2026-12-01)
- **Unit tests:**
  - 676 passed on the dependency set Databricks Apps installs (mcp 1.30, sqlglot 30.35, starlette 1.10, databricks-sdk 0.171).
  - 674 passed on the dev venv.
- **Live read paths:** every rewritten module was checked against a real workspace.
- **Live write paths** on a scratch project, which was deleted afterwards: 27 of 27 calls worked. They covered:
  - creating a project, a branch and a read replica;
  - autoscaling, and scale-to-zero in both directions;
  - updating and deleting an endpoint;
  - enabling the Data API and creating an OAuth role;
  - deleting a branch and the project;
  - the safety refusals.
- **Deployed app:**
  - 60 tools are listed;
  - SQL runs through the service principal's own OAuth login (Postgres 17);
  - stacked statements are rejected;
  - write tools are denied under the read-only profile, with an `isError` result.
- **Security fix:** reproduced on PostgreSQL 15. Before the fix, `SELECT 1; COMMIT; DO $$ … DROP TABLE … $$` through `lakebase_read_query` dropped the table. After it, the guard rejects the payload, and the server rejects it too when the guard is bypassed.

## Open items
- **Database grants:** the database owner must run `deploy/grant_app_readonly.sql` for the deployed app's service principal. Until then it can log in but cannot read user tables.
- **`pg_stat_statements`:** not installed in the deployed app's database, so `lakebase_list_slow_queries` reports that.
- **Not yet exercised live:** migration DDL on a branch, creating a synced table or a change-data-feed sync, Data API row calls, and minting credentials for a user.
- **Data API roles:** roles created through the roles API may not be grantable to `authenticator`. `lakebase_create_db_role(method="sql")` is the fallback.
- **Replica fallback:** there is no circuit breaker yet. With default settings, a read may wait minutes on a dead replica before falling back (estimated, not measured).
- **UI:** the companion UI app is not deployed, and its tool metadata lacks entries for about 31 tools added since v0.3.
- **Lint:** older cosmetic findings remain in files untouched by v0.6.x (unused imports, f-strings without placeholders).
