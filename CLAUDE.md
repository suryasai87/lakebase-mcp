# Lakebase MCP Server — project memory

An MCP server (Python, FastMCP 1.x) that gives AI agents governed tools for Databricks Lakebase Postgres. It runs locally (stdio or streamable HTTP) or as a Databricks App. Current state, version history and open items: [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md).

## Repositories
- The public GitHub repo is the source of truth and takes outside pull requests. A private mirror is kept at the same commit.
- Fast-forward only, never force-push, and push both remotes after every change.
- Test incoming pull requests against current `main` before merging (they have arrived on stale bases with invented API paths). Merge the contributor's commit, so GitHub marks the PR merged, and put fixes in follow-up commits.

## Testing
- `python -m pytest -q` (unit tests need no workspace).
- Also run the suite in a clean venv built from a fresh resolve of `requirements.txt` (for example `uv pip compile requirements.txt`). That is what Databricks Apps installs, and it has differed from the dev venv: mcp, sqlglot, starlette and databricks-sdk all came in at newer versions.
- `tests/test_unit/test_http_app.py` serves the real HTTP app (health, `initialize`, `tools/list`, a governance denial). Keep it green.
- When you add or remove a tool, update all of these:
  - `server/governance/tool_guard.py`
  - the counts and lists in `tests/test_tool_governance.py`
  - the README tool reference and counts
  - `ui/backend/routers/metadata.py`
  - prompts in `server/prompts/templates.py`

## Code rules
- **Lakebase REST**: only through `WorkspaceClient().postgres` (`/api/2.0/postgres/...`), using the helpers in `server/lakebase_api.py`.
  - The helpers resolve names: a project id or display name; `production`/`main`/omitted for the default branch; the read-write endpoint; the database.
  - They run blocking SDK calls with `await la.run(...)`, and handle long-running operations with `la.operation_result` / `la.operation_id`. SDK operation wrappers expose `name()` as a method, and `wait()` raises `TimeoutError`.
  - Check every SDK method, field and update-mask path against the installed SDK source. Never implement endpoints or fields that do not exist; if there is no API, remove the tool.
  - SDK times are protobuf `Timestamp` / `Duration`. Build summaries from `obj.as_dict()`, and use `ToSeconds()` for epoch values.
- **SQL governance invariants** (`server/governance/sql_guard.py`):
  - A statement the guard cannot classify is denied.
  - Writes inside a `WITH` clause and `SELECT INTO` count as writes.
  - `read_query` and `explain_query` accept exactly one statement.
  - `execute_readonly` uses `prepare=True`, so the server itself rejects stacked statements.
- **Tool governance**: write tools call `governance.check_tool_access(...)`. The middleware in `server/main.py` raises `ToolError` on denial; returning a raw content list breaks output-schema validation.
- **Destructive tools** need `confirm=true`. Default and protected branches, and read-write endpoints, are refused.
- **HTTP app**:
  - `build_http_app()` serves FastMCP's routes and starts `mcp.session_manager.run()` and the database pool in the app lifespan. Do not mount FastMCP's app inside another Starlette app.
  - The FastMCP `lifespan` receives the server.
  - Keep `mcp>=1.9.0,<2`. mcp 2.x removed `mcp.server.fastmcp`.

## Deploying as a Databricks App
1. Set `LAKEBASE_HOST`, `LAKEBASE_DATABASE` and `LAKEBASE_ENDPOINT` (the endpoint resource name) in `app.yaml`. With `LAKEBASE_ENDPOINT` set, the app mints OAuth credentials for its own service principal.
2. Register that service principal as a `LAKEBASE_OAUTH_V1` role with `databricks postgres create-role`. A plain SQL `CREATE ROLE` cannot log in with OAuth.
3. Have the database owner run `deploy/grant_app_readonly.sql`.
4. Upload only the runtime files (`server/`, `app.yaml`, `requirements.txt`, `pyproject.toml`), then run `databricks apps deploy`.
5. Verify the deploy:
   - the app is RUNNING;
   - `GET /health` returns 200 when called with a bearer token (without one you get the login redirect);
   - an MCP `tools/list` call over `/mcp` works.

The checked-in `app.yaml` runs with read-only tool and SQL profiles, because REST tools act as the app's service principal.
