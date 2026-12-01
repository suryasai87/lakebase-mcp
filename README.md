# Lakebase MCP Server

A production-ready [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for **Databricks Lakebase** — the managed PostgreSQL service on Databricks with autoscaling, branching, and Unity Catalog governance.

This server gives AI agents (Claude, GPT, Copilot, etc.) full control over Lakebase databases: querying, schema exploration, compute management, branching, migrations, Delta sync, data quality profiling, feature serving, REST Data API, role management, and end-to-end performance observability — all through a standard MCP interface.

Project status, version history and open items: [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md).

---

## Key Capabilities

- **60 tools** across 17 categories — query, schema, projects, branching, compute, migration, sync, synced tables, endpoints, monitoring, observability, quality, query optimization, feature store, UC governance, Data API, roles
- **5 prompt templates** — guided workflows for exploration, migration, sync, autoscaling tuning, and Data API setup
- **1 session resource** — `memo://insights` for accumulating observations during analysis
- **Interactive UI dashboard** — 5-page React + FastAPI app with tool explorer, governance matrix, connection wizard, and pricing calculator
- **Autoscaling-aware** — exponential backoff retry for scale-to-zero, read replica routing, compute lifecycle management
- **Safety-first** — write guard, dangerous function blocking, production branch protection, read-only transaction enforcement
- **Dual output** — markdown tables (human-friendly) or JSON (programmatic) for every tool
- **Fully async** — built on FastMCP with `psycopg` 3.x async connection pooling
- **Query cost attribution** — SQL comment tagging (`/* lakebase_mcp:tool_name */`) + `application_name` for pg_stat_activity
- **Transport flexibility** — streamable-http (default, production) or stdio (`--transport stdio` for Claude Desktop)

---

## Tool Reference (60 Tools)

### Query Tools (3)

| Tool | Description | Read-Only |
|------|-------------|-----------|
| `lakebase_read_query` | Execute read-only SQL (routes to replica if available). Wrapped in `READ ONLY` transaction | Yes |
| `lakebase_execute_query` | Execute read/write SQL. Governed by SQL profile (`LAKEBASE_SQL_PROFILE` or `LAKEBASE_ALLOW_WRITE`). Blocks `pg_terminate_backend`, `pg_cancel_backend`, `pg_reload_conf` | No |
| `lakebase_explain_query` | Show PostgreSQL execution plan (`EXPLAIN FORMAT JSON, VERBOSE`). Optional `ANALYZE` + `BUFFERS` for actual timing | Yes |

### Schema Discovery Tools (4)

| Tool | Description |
|------|-------------|
| `lakebase_list_schemas` | List user schemas (excludes `pg_catalog`, `information_schema`, `pg_toast`) with owners |
| `lakebase_list_tables` | List tables/views in a schema with row estimates (`pg_stat_get_live_tuples`) and sizes (`pg_total_relation_size`) |
| `lakebase_describe_table` | Full table schema: columns, types, nullability, defaults, length/precision, indexes with definitions |
| `lakebase_object_tree` | Hierarchical JSON tree: schemas -> tables -> columns. Includes TABLE, VIEW, MATERIALIZED VIEW |

All project, branch, compute, endpoint, sync, Data API and role tools use the public Lakebase Autoscaling API (`WorkspaceClient().postgres`, `/api/2.0/postgres/...`). Projects can be given by id or display name; `production` / `main` / omitted mean the project's default branch.

### Project Management Tools (5)

| Tool | Description |
|------|-------------|
| `lakebase_list_projects` | List Lakebase projects: id, display name, owner, Postgres version, default branch, last compute activity. Optional `name_contains` filter |
| `lakebase_describe_project` | Project configuration plus every branch and its compute endpoints (type, state, CU range, suspend timeout, hosts) |
| `lakebase_get_connection_string` | Direct and pooled connection strings for a branch's read-write or read-only endpoint. The user is the caller's identity. **Password redacted by default**; `show_password=true` mints a short-lived OAuth token |
| `lakebase_create_project` | Create a project (id, display name, Postgres version, history retention, default CU range and suspend timeout, default branch, tags) |
| `lakebase_delete_project` | Delete a project — requires `confirm=true`; `purge=true` deletes permanently instead of the restorable soft delete |

### Branching Tools (3)

| Tool | Description |
|------|-------------|
| `lakebase_create_branch` | Create a copy-on-write branch (instant, shared storage) from the default or a chosen parent branch; optional `ttl_hours` expiry |
| `lakebase_list_branches` | List branches with default/protected flags, state, source branch, logical size, creation and expiry time |
| `lakebase_delete_branch` | Delete a branch (irreversible). **The default branch and protected branches cannot be deleted** — checked against the API's own flags |

### Compute Management Tools (4)

| Tool | Description |
|------|-------------|
| `lakebase_get_compute_status` | Endpoint state, pending state, CU range, scale-to-zero timeout, hosts, last activity, disabled flag |
| `lakebase_configure_autoscaling` | Set the min/max CU range (0.5–64 CU, max spread 16 CU) with `update_endpoint` |
| `lakebase_configure_scale_to_zero` | Enable auto-suspend with an inactivity timeout (60–604800 s) or disable it (`no_suspension`) |
| `lakebase_create_read_replica` | Add a read-only endpoint with its own CU range. Shares storage (no data duplication) |

### Migration Tools (2)

| Tool | Description |
|------|-------------|
| `lakebase_prepare_migration` | Create a temporary `migration-*` branch (24 h expiry by default) from the default branch and run the DDL there over an OAuth-authenticated connection |
| `lakebase_complete_migration` | `apply=true`: replay the DDL on the default branch, then delete the migration branch. `apply=false`: delete the branch and discard the changes |

### Sync Tools (2) — Lakebase → Delta

| Tool | Description |
|------|-------------|
| `lakebase_create_sync` | Continuously materialize the change data feed of every table in a Postgres schema as Delta tables in an existing Unity Catalog schema (CDF configuration, Beta). The Delta tables hold change history |
| `lakebase_list_syncs` | List the database's CDF configurations with per-table status |

### Synced Tables Tools (3) — Delta → Lakebase

| Tool | Description |
|------|-------------|
| `lakebase_create_synced_table` | Sync one Unity Catalog table into Lakebase (primary key columns + `SNAPSHOT` / `TRIGGERED` / `CONTINUOUS` scheduling) |
| `lakebase_delete_synced_table` | Delete a synced table — **drops the Postgres table and removes it from Unity Catalog**; requires `confirm=true` |
| `lakebase_get_sync_status` | State, message, pipeline and last sync of a synced table (ONLINE alone does not mean the data is fresh) |

### Endpoint Management Tools (4)

| Tool | Description |
|------|-------------|
| `lakebase_list_endpoints` | List the compute endpoints of one branch or of every branch, with type, state, CU range and hosts |
| `lakebase_create_endpoint` | Create a read-only endpoint on a branch |
| `lakebase_update_endpoint` | Change CU range, scale-to-zero timeout or the `disabled` flag; only the fields passed are updated |
| `lakebase_delete_endpoint` | Delete a read-only endpoint. Read-write endpoints are refused (use `disabled=true` instead) |

### Monitoring Tools (3)

| Tool | Description |
|------|-------------|
| `lakebase_replication_status` | Query `pg_stat_replication` for active replication slots, WAL lag, replay lag, and replica state |
| `lakebase_wal_statistics` | Query `pg_stat_wal` for WAL generation rate, buffers, sync metrics. Useful for sizing and CDC throughput estimation |
| `lakebase_cdc_monitor` | Monitor WAL-based CDC (`wal2delta`) pipeline: slot status, confirmed flush LSN, replication lag, consumer health |

### Data Quality Tools (1)

| Tool | Description |
|------|-------------|
| `lakebase_profile_table` | Per-column statistics: null%, cardinality, min/max, mean, stddev (numeric), distinct counts. Configurable sample size (100–1M rows) |

### Query Optimization Tools (3)

| Tool | Description |
|------|-------------|
| `lakebase_list_slow_queries` | List slowest queries in the current database from `pg_stat_statements`, ranked by total/mean time, calls, or rows. Shows call count, timing stats, rows per call, and shared buffer cache hit ratio. Requires the `pg_stat_statements` extension; query text of other roles is shown only if the server's role has `pg_read_all_stats` |
| `lakebase_index_usage` | Analyze index usage from `pg_stat_user_indexes`. Shows scan count, tuple reads, size, and lists non-primary/unique indexes with zero scans — with the window the counters cover, so they are verified before anyone drops them |
| `lakebase_table_scan_stats` | Compare sequential vs index scan statistics from `pg_stat_user_tables`. Identifies tables with high seq scans and low index usage that are candidates for new indexes |

Statistics are read from the **primary** compute and are per compute: scans served by read replicas are not included, and counters start again from zero when the compute restarts (including resume from scale-to-zero). Every result states the time its counters start from. `lakebase_slow_operations` (Observability) measures latency inside this MCP server; `lakebase_list_slow_queries` measures it inside Postgres.

### Feature Store Tools (2)

| Tool | Description |
|------|-------------|
| `lakebase_lookup_features` | Low-latency (<10ms) feature point lookup by entity keys. Supports column selection |
| `lakebase_list_feature_tables` | List all feature-serving tables in a schema with row counts and sizes |

### Unity Catalog Governance Tools (4)

| Tool | Description |
|------|-------------|
| `lakebase_get_uc_permissions` | Get effective UC permissions on any securable (catalog, schema, table). Shows direct and inherited grants with source |
| `lakebase_check_my_access` | Check current user's effective privileges on a Lakebase catalog/schema/table. Shows SELECT, MODIFY, CREATE status |
| `lakebase_governance_summary` | Combined view: MCP SQL governance + MCP tool governance + UC permissions. Recommends optimal profile |
| `lakebase_list_catalog_grants` | List all grants on a catalog and its schemas. Shows which principals have what privileges |

### Data API Tools (7)

| Tool | Description |
|------|-------------|
| `lakebase_data_api_get` | Query rows via REST with PostgREST filtering (eq, gte, lte, neq, like, in), column selection, resource embedding, sorting, pagination, and read replica routing |
| `lakebase_data_api_insert` | Insert rows via REST POST (single or bulk up to 1000 rows). Returns inserted rows with server-generated values |
| `lakebase_data_api_update` | Update rows via REST PATCH with required filters to prevent full-table updates |
| `lakebase_data_api_delete` | Delete rows via REST DELETE with required filters to prevent full-table deletes |
| `lakebase_data_api_schema` | Fetch OpenAPI 3 schema for client generation (TypeScript, Python, Go) or Postman/Swagger import |
| `lakebase_data_api_configure` | Enable the Data API on a database, or update only the settings that change: exposed schemas, max rows, CORS origins, OpenAPI mode, Server-Timing headers |
| `lakebase_data_api_status` | Data API enablement, base URL, exposed and available schemas, OpenAPI mode |

### Role Management Tools (4)

| Tool | Description |
|------|-------------|
| `lakebase_create_db_role` | Register a user, service principal or group as an OAuth (`LAKEBASE_OAUTH_V1`) Postgres role through the roles API; `method='sql'` uses `databricks_create_role()` instead |
| `lakebase_setup_data_api_access` | Grant authenticator role, schema USAGE, and table privileges for Data API access — full setup in one call |
| `lakebase_generate_credential` | Generate a short-lived (1-hour) OAuth token for PostgreSQL or Data API access. Redacted by default |
| `lakebase_list_db_roles` | List a branch's Postgres roles from the roles API: identity type, auth method, memberships. Excludes system roles by default |

### Observability Tools (5)

| Tool | Description |
|------|-------------|
| `lakebase_performance_metrics` | Latency percentile stats (p50/p90/p99/mean/max) for all operations. Filter by layer: `tool_call` (end-to-end), `sql_query`/`sql_readonly` (database), `data_api` (REST), `connection` (pool). Configurable time window |
| `lakebase_slow_operations` | List slowest operations above a threshold, sorted by duration. Shows operation type, SQL prefix, HTTP status codes, and row counts. Use to identify bottlenecks |
| `lakebase_error_rates` | Error counts and rates per operation. Identifies unreliable endpoints or tools at a glance |
| `lakebase_server_health` | High-level health dashboard: uptime, total operations, error rate, metric buffer usage, and last-60-seconds summary |
| `lakebase_reset_metrics` | Clear all collected metrics for a clean baseline after config changes or deployments |

### Insights (1 tool + 1 resource)

| Name | Type | Description |
|------|------|-------------|
| `lakebase_append_insight` | Tool | Record observations during analysis. Accumulates in session memo |
| `memo://insights` | Resource | Read all recorded insights as a bullet list |

---

## Prompt Templates (5)

Reusable prompt templates that guide agents through common multi-step workflows:

| Prompt | Use Case | Tools Used |
|--------|----------|------------|
| `lakebase_explore_database` | Step-by-step database exploration | `list_schemas` -> `list_tables` -> `describe_table` -> `read_query` -> `profile_table` -> `append_insight` |
| `lakebase_safe_migration` | Branch-based schema migration | `prepare_migration` -> `read_query` (test) -> `explain_query` (validate) -> `complete_migration` |
| `lakebase_setup_sync` | Delta <-> Lakebase synchronization | `create_sync` -> `list_syncs` |
| `lakebase_autoscaling_tuning` | Monitor and tune compute autoscaling | `get_compute_status` -> `get_compute_metrics` -> `configure_autoscaling` -> `configure_scale_to_zero` -> `create_read_replica` |
| `lakebase_data_api_setup` | Set up and use the REST Data API | `data_api_status` -> `create_db_role` -> `setup_data_api_access` -> `data_api_configure` -> `data_api_get` |

**Usage in Claude Code:**
```
Use the lakebase_explore_database prompt to guide your exploration of my database.
```

**Usage in Python MCP client:**
```python
prompt = await session.get_prompt("lakebase_autoscaling_tuning")
print(prompt.messages[0].content.text)
```

---

## Autoscaling-Aware Design

This server is purpose-built for Lakebase Autoscaling compute:

### Scale-to-Zero Retry
When compute is suspended, the first connection attempt fails. The server retries with exponential backoff:
- Attempts: 5 (configurable via `LAKEBASE_S2Z_RETRY_ATTEMPTS`)
- Delays: 0.5s -> 1.0s -> 2.0s -> 4.0s -> 8.0s (capped at `LAKEBASE_S2Z_MAX_DELAY`)
- Catches: `OperationalError`, `ConnectionException`, `ConnectionRefusedError`, `OSError`

### Read Replica Routing
- `lakebase_read_query` calls `execute_readonly()` which prefers the replica pool
- `lakebase_execute_query` always uses the primary pool
- Automatic fallback to primary if replica is unavailable

### Connection Health
- Pre-checkout health checks (`AsyncConnectionPool.check_connection`)
- Max lifetime: 300s — stale connections recycled
- Max idle: 60s — idle connections evicted
- Reconnect timeout: 30s

### Autoscaling-Aware Error Messages
| Condition | Message |
|-----------|---------|
| Scale-to-zero wake-up | "Compute is waking up... Retries exhausted. Try again shortly." |
| Connection refused | "Cannot connect. Possible: suspended, restarting, autoscaling in progress." |
| Connection terminated | "Connection terminated during restart/scaling. Pool will reconnect." |
| Permission denied | "UC permissions don't allow this operation." |
| Table not found | "Use `lakebase_list_tables` to discover available tables." |
| Syntax error | "SQL syntax error — {details}." |
| Query timeout | "Try limiting rows with LIMIT or simplifying query." |

---

## Query Cost Attribution

Inspired by Snowflake's `QUERY_TAG` pattern, Lakebase MCP provides two layers of query attribution for cost tracking and observability:

### 1. Application-Level Tagging
All connections include `application_name=lakebase_mcp` in the connection string. This appears in:
- `pg_stat_activity.application_name` — identify MCP sessions in active queries
- PostgreSQL logs — filter MCP traffic in log analysis

### 2. Tool-Level SQL Comments
Each query is prefixed with a SQL comment identifying the originating tool:
```sql
/* lakebase_mcp:lakebase_read_query */ SELECT * FROM users LIMIT 10;
```
This appears in:
- `pg_stat_statements` — aggregate cost by tool
- Query logs — trace individual tool invocations

---

## Data API (REST Interface)

Lakebase v0.4.0 adds full support for the Databricks Lakebase Data API — a PostgREST-based REST interface that exposes tables as HTTP resources.

### Why Data API?

- **No PostgreSQL driver needed** — HTTP-native access from any language or platform
- **PostgREST compatible** — use existing PostgREST client libraries
- **OpenAPI schema** — auto-generate typed clients for TypeScript, Python, Go
- **Built-in filtering** — eq, gte, lte, neq, like, in operators on any column
- **Resource embedding** — join related tables in a single request
- **Read replica routing** — lower latency for read-heavy workloads
- **Row-Level Security** — per-user data isolation via `current_user`

### Quick Start

```bash
# 1. Check if Data API is enabled
> lakebase_data_api_status(project_name="my-project")

# 2. Create a role for your service principal
> lakebase_create_db_role(identity_name="8c01cfb1-...", identity_type="SERVICE_PRINCIPAL")

# 3. Grant Data API access
> lakebase_setup_data_api_access(identity_name="8c01cfb1-...", privileges=["SELECT", "INSERT", "UPDATE", "DELETE"])

# 4. Query via REST
> lakebase_data_api_get(project_name="my-project", table="clients", filters={"status": "eq.active"}, order="name.asc", limit=10)
```

### Data API URL Pattern

```
https://<endpoint-id>.database.<region>.cloud.databricks.com/api/2.0/workspace/<workspace-id>/rest/<database>/<schema>/<table>
```

### Filter Operators

| Operator | Example | Description |
|----------|---------|-------------|
| `eq` | `?status=eq.active` | Equals |
| `gte` | `?id=gte.2` | Greater than or equal |
| `lte` | `?price=lte.100` | Less than or equal |
| `neq` | `?status=neq.draft` | Not equal |
| `like` | `?name=like.*Smith*` | Pattern match |
| `in` | `?category=in.(a,b,c)` | In set |

### Authentication

Data API uses Databricks OAuth bearer tokens. Each request requires:
1. A valid OAuth token (`Authorization: Bearer <token>`)
2. A matching Postgres role created via `databricks_create_role`
3. The role granted to `authenticator`
4. Table-level privileges on the target schema

Use `lakebase_generate_credential` to mint tokens, or `lakebase_setup_data_api_access` for the full role + permissions setup.

---

## Safety Controls

| Control | Details |
|---------|---------|
| **Write guard** | All write/DDL queries blocked unless `LAKEBASE_ALLOW_WRITE=true` (legacy) or governed by `LAKEBASE_SQL_PROFILE` |
| **SQL governance** | sqlglot-based AST parsing classifies all 17 SQL statement types with per-type allow/deny |
| **Tool access control** | Per-tool allow/deny lists with pre-built profiles (read_only, analyst, developer, admin) |
| **Read-only transactions** | `lakebase_read_query` / `lakebase_explain_query` run exactly one statement inside `SET TRANSACTION READ ONLY`; the extended query protocol makes the server reject stacked statements |
| **Dangerous function blocking** | `pg_terminate_backend`, `pg_cancel_backend`, `pg_reload_conf` are rejected at validation |
| **Production branch protection** | `lakebase_delete_branch` refuses to delete `production` or `main` |
| **Row limits** | Queries capped at `LAKEBASE_MAX_ROWS` (default: 1000) |
| **Query timeout** | `connect_timeout` enforced via `LAKEBASE_QUERY_TIMEOUT` (default: 30s) |
| **Credential redaction** | `get_connection_string` redacts passwords by default — returns `****` unless `show_password=true` is explicitly passed |
| **Input validation** | Pydantic models enforce bounds on all parameters (CU ranges, timeouts, sample sizes) |

---

## Fine-Grained Governance

The server provides **dual-layer governance** for controlling what AI agents can do — matching and exceeding Snowflake MCP's access control capabilities.

### Architecture

```
Request: lakebase_execute_query("DROP TABLE users")

Layer 1 — Tool Access Control
  Is "lakebase_execute_query" permitted? → check tool profile/allow/deny

Layer 2 — SQL Statement Governance
  Parse "DROP TABLE users" via sqlglot → SQLStatementType.DROP
  Is DROP in allowed types? → check SQL profile/allow/deny

Both layers must PASS for execution to proceed.
```

### SQL Statement Profiles

The server classifies SQL using **sqlglot AST parsing** (not regex) to accurately handle CTEs, subqueries, multi-statement SQL, and Postgres-specific syntax.

| Profile | Allowed Statement Types |
|---------|------------------------|
| `read_only` | SELECT, SHOW, DESCRIBE, EXPLAIN |
| `analyst` | read_only + INSERT, SET |
| `developer` | analyst + UPDATE, DELETE, CREATE, ALTER, CALL |
| `admin` | All 17 types (SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, MERGE, TRUNCATE, GRANT, REVOKE, USE, SHOW, DESCRIBE, EXPLAIN, SET, CALL) |

### Tool Access Profiles

| Profile | Allowed Tool Categories |
|---------|------------------------|
| `read_only` | sql_query, schema_read, project_read, branch_read, compute_read, sync_read, synced_tables_read, endpoint_read, data_api_read, role_read, monitoring, observability, quality, query_optimization, feature_read, insight, uc_governance |
| `analyst` | Same as read_only |
| `developer` | read_only + branch_write, compute_write, migration, sync_write, synced_tables_write, endpoint_write, data_api_write, role_write |
| `admin` | All categories |

### Quick Start Examples

**Read-only agent** (most restrictive — ideal for coding assistants):
```bash
export LAKEBASE_SQL_PROFILE=read_only
export LAKEBASE_TOOL_PROFILE=read_only
export LAKEBASE_TOOL_DENIED=lakebase_execute_query  # force read_query only
```

**Analyst agent** (SELECT + INSERT for staging):
```bash
export LAKEBASE_SQL_PROFILE=analyst
export LAKEBASE_TOOL_PROFILE=analyst
```

**Developer agent** (full CRUD, no admin):
```bash
export LAKEBASE_SQL_PROFILE=developer
export LAKEBASE_TOOL_PROFILE=developer
```

**Legacy mode** (backward compatible — no governance env vars):
```bash
export LAKEBASE_ALLOW_WRITE=false  # same behavior as before
```

### YAML Configuration (Optional)

For complex policies, use a YAML file instead of env vars:

```bash
export LAKEBASE_GOVERNANCE_CONFIG=/path/to/governance.yaml
```

See [`governance.yaml.example`](governance.yaml.example) for the full reference.

### Governance Environment Variables

| Variable | Values | Default | Description |
|----------|--------|---------|-------------|
| `LAKEBASE_SQL_PROFILE` | `read_only`, `analyst`, `developer`, `admin` | *(empty = legacy)* | SQL permission profile |
| `LAKEBASE_TOOL_PROFILE` | `read_only`, `analyst`, `developer`, `admin` | *(empty = legacy)* | Tool access profile |
| `LAKEBASE_SQL_ALLOWED_TYPES` | comma-separated types | *(empty)* | Additional allowed SQL types |
| `LAKEBASE_SQL_DENIED_TYPES` | comma-separated types | *(empty)* | Denied SQL types (overrides profile) |
| `LAKEBASE_TOOL_ALLOWED_CATEGORIES` | comma-separated categories | *(empty)* | Additional allowed tool categories |
| `LAKEBASE_TOOL_DENIED_CATEGORIES` | comma-separated categories | *(empty)* | Denied tool categories |
| `LAKEBASE_TOOL_ALLOWED` | comma-separated tool names | *(empty)* | Individual tool allow list |
| `LAKEBASE_TOOL_DENIED` | comma-separated tool names | *(empty)* | Individual tool deny list |
| `LAKEBASE_GOVERNANCE_CONFIG` | file path | *(empty)* | Path to governance.yaml |

---

## Unity Catalog Integration

Lakebase MCP integrates with Unity Catalog governance at three levels:

### Level 1: Permission Introspection

Agents can query their own UC permissions before attempting operations:

```
> What can I access in the hls_amer_catalog?

Agent calls: lakebase_governance_summary(catalog="hls_amer_catalog")

Result:
  SQL Governance: read_only (SELECT, SHOW, DESCRIBE, EXPLAIN)
  Tool Access: all read-only tools
  UC Privileges: SELECT, USE_CATALOG, USE_SCHEMA
  Recommended profile: read_only or analyst
```

### Level 2: Federated Catalogs

Lakebase databases are registered as **foreign catalogs** in Unity Catalog:
- Schemas and tables appear in Catalog Explorer
- UC grants (SELECT, MODIFY, etc.) control metadata access
- Credential vending respects UC permissions
- Row filters and column masks can be applied

### Level 3: Three-Layer Access Control

```
Agent Request → MCP Tool Governance → SQL Statement Governance → UC Permission Check
                (tool_guard.py)        (sql_guard.py)             (PostgreSQL + UC grants)

Layer 1: Is the tool allowed?        (LAKEBASE_TOOL_PROFILE)
Layer 2: Is the SQL type allowed?    (LAKEBASE_SQL_PROFILE)
Layer 3: Does UC permit this object? (Unity Catalog grants)
```

All three layers must permit an operation for it to succeed.

---

## UI Dashboard

A full-featured React + FastAPI web app for exploring, configuring, and estimating costs for the Lakebase MCP Server. Deployed as a Databricks App.

### Pages (5)

| Page | Path | Description |
|------|------|-------------|
| **Home** | `/` | Stats overview (58 tools, 16 categories, 4 profiles, 5 prompts), quick links |
| **Tool Explorer** | `/tools` | Browse all 58 tools by category, search, filter, view parameters and annotations |
| **Connect** | `/connect` | Connection wizard with config snippets for Claude Desktop, Claude Code, Python, curl |
| **Governance** | `/governance` | Interactive access control matrices for SQL profiles and tool profiles |
| **Pricing Calculator** | `/pricing` | Token cost estimator, compute/storage calculators, competitive comparison |

### Pricing Calculator

The pricing page provides interactive cost estimation across three dimensions:

- **Token Cost Calculator** — Select Claude model (Opus/Sonnet/Haiku), adjust tool calls per session, see per-call and per-session costs. Includes model recommendation banners (e.g., "Switch to Sonnet for 40% savings")
- **Compute Cost Estimator** — Choose CU size (0.5-32), region, and usage pattern (always-on vs scale-to-zero). Calculates monthly DBU cost
- **Storage Cost Estimator** — Input database size and branches. Highlights that branches are free (copy-on-write)
- **Total Monthly Estimate** — Combined token + compute + storage with adjustable sessions/month
- **Competitive Comparison** — Side-by-side Lakebase vs Snowflake MCP vs Teradata MCP: compute costs, session costs, tool counts, governance layers, and key differentiators
- **Cost Optimization Tips** — Actionable recommendations (prompt caching, model selection, scale-to-zero, batch API)

### Build and Deploy

```bash
# Build frontend
python ui/build.py

# Deploy to Databricks Apps
python ui/deploy_to_databricks.py --app-name lakebase-mcp-ui

# Hard redeploy (delete and recreate)
python ui/deploy_to_databricks.py --app-name lakebase-mcp-ui --hard-redeploy
```

### UI Tests (44 tests)

```bash
cd ui/frontend
npx vitest run
```

| Test Suite | Tests | Coverage |
|-----------|-------|----------|
| App.test.jsx | 7 | Routing, navigation, all 5 pages |
| PricingCalculator.test.jsx | 10 | All 6 sections, model selector, optimization tips |
| ConnectionWizard.test.jsx | 7 | Config generation, copy buttons, tabs |
| ToolCard.test.jsx | 6 | Tool rendering, parameters, annotations |
| GovernanceMatrix.test.jsx | 5 | Profile matrices, SQL/tool governance |
| CategoryAccordion.test.jsx | 4 | Category grouping, expansion, tool counts |
| ProfileSelector.test.jsx | 5 | Profile switching, badge counts |

---

## Quick Start

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A Databricks workspace with Lakebase enabled
- Databricks CLI authenticated (`databricks auth login`)

### 1. Clone and Install

```bash
git clone https://github.com/suryasai87/lakebase-mcp.git
cd lakebase-mcp
uv sync
```

### 2. Configure Environment

Create a `.env` file or export these environment variables:

```bash
# Required — Lakebase connection
export LAKEBASE_HOST="ep-your-endpoint.database.us-east-1.cloud.databricks.com"
export LAKEBASE_DATABASE="databricks_postgres"

# Optional — Databricks workspace (for compute/project/branching tools)
export DATABRICKS_HOST="https://your-workspace.cloud.databricks.com"

# Optional — Read replica
export LAKEBASE_REPLICA_HOST=""

# Optional — Safety (defaults shown)
export LAKEBASE_ALLOW_WRITE="false"
export LAKEBASE_MAX_ROWS="1000"
export LAKEBASE_QUERY_TIMEOUT="30"

# Optional — Scale-to-zero retry (defaults shown)
export LAKEBASE_S2Z_RETRY_ATTEMPTS="5"
export LAKEBASE_S2Z_RETRY_DELAY="0.5"

# Optional — Pool lifecycle (defaults shown)
export LAKEBASE_POOL_MAX_LIFETIME="300"
export LAKEBASE_POOL_MAX_IDLE="60"
```

### 3. Run Locally

```bash
# Default: Streamable HTTP (production, stateless, horizontal scaling)
uv run lakebase-mcp

# Alternative: stdio transport (for Claude Desktop direct integration)
uv run lakebase-mcp --transport stdio
```

The server starts on `http://localhost:8000/mcp` using Streamable HTTP transport by default.

### 4. Connect an AI Agent

#### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "lakebase": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

#### Claude Code (`.claude/mcp.json`)

```json
{
  "mcpServers": {
    "lakebase": {
      "type": "streamable_http",
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

#### Any MCP Client (Python)

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client("http://localhost:8000/mcp") as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()

        # List all 58 tools
        tools = await session.list_tools()

        # Run a query
        result = await session.call_tool(
            "lakebase_read_query",
            arguments={"sql": "SELECT current_database(), version()"}
        )
        print(result.content[0].text)
```

---

## Deploy to Databricks

### Option A: Databricks Apps (Recommended)

1. **Create the app**

```bash
databricks apps create lakebase-mcp-server --profile DEFAULT
databricks apps get lakebase-mcp-server --profile DEFAULT   # note service_principal_client_id
```

2. **Point it at your Lakebase endpoint** in `app.yaml`: `LAKEBASE_HOST` (the endpoint host), `LAKEBASE_DATABASE`, and `LAKEBASE_ENDPOINT` (the endpoint resource name, `projects/<project>/branches/<branch>/endpoints/<endpoint>`). With `LAKEBASE_ENDPOINT` set, the app mints short-lived OAuth credentials for its own service principal.

3. **Give the app's service principal database access**

```bash
# Register the SP as an OAuth identity role (a plain SQL CREATE ROLE cannot log in with OAuth)
databricks postgres create-role projects/<project>/branches/<branch> \
  --role-id sp-lakebase-mcp-server \
  --json '{"spec":{"identity_type":"SERVICE_PRINCIPAL","postgres_role":"<SP_CLIENT_ID>","auth_method":"LAKEBASE_OAUTH_V1"}}' \
  --profile DEFAULT
```

Then, as the database owner, run [`deploy/grant_app_readonly.sql`](deploy/grant_app_readonly.sql) (Lakebase SQL editor or psql) with `<APP_SP_CLIENT_ID>` replaced. It grants read-only access to the schemas you own. REST-backed tools (projects, branches, compute, ...) run as the same service principal and only see Lakebase projects it has been granted access to.

4. **Upload and deploy**

```bash
DATABRICKS_USERNAME=$(databricks current-user me --profile DEFAULT | jq -r .userName)

databricks workspace import-dir . "/Workspace/Users/$DATABRICKS_USERNAME/lakebase-mcp-server" \
  --overwrite --profile DEFAULT   # stage only server/, app.yaml, requirements.txt, pyproject.toml

databricks apps deploy lakebase-mcp-server \
  --source-code-path "/Workspace/Users/$DATABRICKS_USERNAME/lakebase-mcp-server" \
  --profile DEFAULT
```

5. **Access the MCP endpoint** (send a Databricks OAuth token as `Authorization: Bearer ...`)

```
https://lakebase-mcp-server-<workspace-id>.aws.databricksapps.com/mcp
```

### Option B: Unity Catalog MCP Catalog Registration

After deploying, register the server in the UC MCP Catalog so all workspace users can discover it:

```bash
uv run python deploy/register_mcp_catalog.py
```

Edit `deploy/register_mcp_catalog.py` to set your actual app URL before running.

---

## Architecture

```
lakebase-mcp/
├── server/
│   ├── main.py              # FastMCP server, lifespan, tool registration, governance wiring
│   ├── config.py            # Environment-based configuration (21 vars)
│   ├── db.py                # Async connection pool (S2Z retry + replica routing + query tagging)
│   ├── auth.py              # Databricks SDK auth (OBO + standard) + UC permissions + credential generation
│   ├── data_api_client.py   # HTTP client for PostgREST Data API (GET/POST/PATCH/DELETE)
│   ├── governance/
│   │   ├── sql_guard.py     # sqlglot-based SQL statement classification (17 types)
│   │   ├── tool_guard.py    # Per-tool access control (27 categories, 4 profiles)
│   │   └── policy.py        # Unified policy engine (env vars + YAML)
│   ├── tools/
│   │   ├── query.py         # 3 tools: read, execute, explain
│   │   ├── schema.py        # 4 tools: schemas, tables, describe, tree
│   │   ├── instance.py      # 7 tools: projects, describe, connection string, create/delete project, credentials
│   │   ├── branching.py     # 3 tools: create, list, delete branches
│   │   ├── compute.py       # 6 tools: autoscaling, S2Z, metrics, replicas
│   │   ├── migration.py     # 2 tools: prepare, complete
│   │   ├── sync.py          # 2 tools: create sync, list syncs
│   │   ├── synced_tables.py # 4 tools: list, create, delete, status for synced tables
│   │   ├── endpoints.py    # 4 tools: list, create, update, delete endpoints
│   │   ├── monitoring.py   # 3 tools: replication status, WAL stats, CDC monitor
│   │   ├── quality.py       # 1 tool: profile table
│   │   ├── query_optimization.py # 3 tools: slow queries, index usage, table scan stats
│   │   ├── feature_store.py # 2 tools: lookup, list feature tables
│   │   ├── uc_governance.py # 4 tools: UC permissions, access check, governance summary, catalog grants
│   │   ├── data_api.py     # 7 tools: REST CRUD, OpenAPI, configure, status
│   │   └── roles.py        # 4 tools: role create, Data API access setup, credential generation, role listing
│   ├── resources/
│   │   └── insights.py      # memo://insights resource + append tool
│   ├── prompts/
│   │   └── templates.py     # 5 prompt templates
│   └── utils/
│       ├── errors.py        # Autoscaling-aware error handling
│       ├── formatting.py    # Markdown/JSON response formatting
│       └── pagination.py    # Cursor-based pagination
├── ui/
│   ├── backend/
│   │   ├── app.py           # FastAPI app serving React SPA + API
│   │   └── routers/
│   │       └── metadata.py  # 12 API endpoints (tools, governance, pricing)
│   ├── frontend/
│   │   ├── src/
│   │   │   ├── App.jsx      # Router with 5 animated pages
│   │   │   ├── components/
│   │   │   │   └── Layout.jsx  # Sidebar navigation, app bar
│   │   │   ├── pages/
│   │   │   │   ├── Home.jsx              # Dashboard with stats and quick links
│   │   │   │   ├── ToolExplorer.jsx      # Tool browser with search and filters
│   │   │   │   ├── ConnectionWizard.jsx  # MCP client connection setup
│   │   │   │   ├── GovernanceDashboard.jsx # Access control matrices
│   │   │   │   └── PricingCalculator.jsx # Cost estimators and comparison
│   │   │   └── hooks/
│   │   │       └── useApi.js  # Shared fetch hook
│   │   └── __tests__/       # 44 Vitest tests (7 suites)
│   ├── build.py             # Frontend build script
│   ├── deploy_to_databricks.py  # Staging-based deployment
│   └── app.yaml             # Databricks App config for UI
├── tests/
│   ├── test_unit/           # 39+ unit tests (no connection needed)
│   ├── test_integration/    # Live connection tests
│   └── test_e2e/            # Full MCP protocol tests
├── deploy/
│   └── register_mcp_catalog.py  # Unity Catalog registration
├── eval/
│   └── evaluation.xml       # 10 evaluation Q&A pairs
├── app.yaml                 # Databricks App configuration (MCP server)
├── pyproject.toml           # Project metadata (v0.6.2)
├── requirements.txt         # Pip-compatible requirements (includes sqlglot for SQL governance)
└── TESTING_SCENARIOS.md     # Comprehensive test scenarios for all 58 tools
```

---

## Running Tests

```bash
# Unit tests (no Lakebase connection needed)
uv run pytest tests/test_unit/ -v

# Integration tests (requires LAKEBASE_LIVE_TEST=true + connection)
LAKEBASE_LIVE_TEST=true uv run pytest tests/test_integration/ -v

# E2E tests (requires running MCP server)
LAKEBASE_E2E_TEST=true MCP_SERVER_URL=http://localhost:8000/mcp \
  uv run pytest tests/test_e2e/ -v
```

---

## Configuration Reference

| Environment Variable | Default | Description |
|---------------------|---------|-------------|
| `LAKEBASE_HOST` | *(required)* | Lakebase endpoint hostname |
| `LAKEBASE_DATABASE` | *(required)* | Database name |
| `LAKEBASE_PORT` | `5432` | PostgreSQL port |
| `DATABRICKS_HOST` | *(optional)* | Workspace URL (for compute/project/branching tools) |
| `LAKEBASE_REPLICA_HOST` | *(empty)* | Read replica hostname |
| `LAKEBASE_REPLICA_PORT` | `5432` | Read replica port |
| `LAKEBASE_PG_USER` | *(from .pgpass)* | Explicit PostgreSQL username |
| `LAKEBASE_PG_PASSWORD` | *(from .pgpass)* | Explicit PostgreSQL password |
| `LAKEBASE_ALLOW_WRITE` | `false` | Allow write/DDL queries |
| `LAKEBASE_MAX_ROWS` | `1000` | Max rows per query result |
| `LAKEBASE_QUERY_TIMEOUT` | `30` | Query timeout / connect timeout (seconds) |
| `LAKEBASE_S2Z_RETRY_ATTEMPTS` | `5` | Scale-to-zero connection retries |
| `LAKEBASE_S2Z_RETRY_DELAY` | `0.5` | Base retry delay (seconds, doubles each attempt) |
| `LAKEBASE_S2Z_MAX_DELAY` | `10.0` | Max retry delay cap (seconds) |
| `LAKEBASE_POOL_MIN` | `2` | Minimum pool connections |
| `LAKEBASE_POOL_MAX` | `10` | Maximum pool connections |
| `LAKEBASE_POOL_MAX_LIFETIME` | `300` | Max connection age (seconds) |
| `LAKEBASE_POOL_MAX_IDLE` | `60` | Max idle time before eviction (seconds) |
| `LAKEBASE_ENDPOINT` | — | Endpoint resource name; when set (and `LAKEBASE_PG_PASSWORD` is not), the server mints OAuth credentials for its own identity |
| `LAKEBASE_REPLICA_ENDPOINT` | — | Same, for the read replica |

---

## Example Conversations

### Explore a Database

> **You**: What tables are in my Lakebase database? Show me the biggest one.
>
> **Agent**: *Calls `lakebase_list_schemas` -> `lakebase_list_tables` -> `lakebase_describe_table`*
>
> Your database has 3 schemas (public, analytics, staging) with 24 tables total. The largest is `public.transactions` with ~2.4M rows...

### Tune Autoscaling

> **You**: My dev database is costing too much. Can you enable scale-to-zero?
>
> **Agent**: *Calls `lakebase_get_compute_status` -> `lakebase_configure_scale_to_zero`*
>
> Done. Your dev branch now suspends after 60s of inactivity and wakes in ~200ms on the next query. Based on your metrics, the compute was idle 78% of the time — this should significantly reduce costs.

### Safe Schema Migration

> **You**: Add a `last_login` column to the users table, but test it first.
>
> **Agent**: *Calls `lakebase_prepare_migration` -> `lakebase_describe_table` (on branch) -> `lakebase_complete_migration(apply=true)`*
>
> Migration applied. The `last_login` timestamp column is now on the production `users` table. I tested it on a branch first to verify no existing queries were broken.

### Set Up Feature Serving

> **You**: Sync the customer_features table from Delta Lake to Lakebase for real-time serving.
>
> **Agent**: *Calls `lakebase_create_sync` with direction=delta_to_lakebase, frequency=continuous*
>
> Continuous sync pipeline created. The `analytics.ml.customer_features` Delta table will stream changes to Lakebase. Use `lakebase_lookup_features` for sub-millisecond lookups.

### Set Up Data API Access

> **You**: Set up REST API access for my service principal on the production database.
>
> **Agent**: *Calls `lakebase_data_api_status` -> `lakebase_create_db_role` -> `lakebase_setup_data_api_access` -> `lakebase_data_api_configure`*
>
> Done. I've created an OAuth role for your service principal, granted it SELECT/INSERT/UPDATE/DELETE on the public schema, and enabled the OpenAPI endpoint. You can now query tables via REST at the Data API URL.

### Query via Data API

> **You**: Show me active clients from the REST API, sorted by name.
>
> **Agent**: *Calls `lakebase_data_api_get` with table="clients", filters={"status": "eq.active"}, order="name.asc"*
>
> Found 42 active clients. Here are the first 10 sorted by name...

### Profile Data Quality

> **You**: Check the data quality of the orders table.
>
> **Agent**: *Calls `lakebase_profile_table` with table_name="public.orders"*
>
> | Column | Type | Nulls% | Distinct | Min | Max | Avg |
> |--------|------|--------|----------|-----|-----|-----|
> | order_id | integer | 0% | 50000 | 1 | 50000 | 25000.5 |
> | amount | numeric | 2.3% | 4521 | 0.99 | 9999.99 | 142.87 |
> | status | text | 0% | 5 | | | |

---

## Authentication

The server supports multiple authentication modes:

| Mode | When | How |
|------|------|-----|
| **On-Behalf-Of (OBO)** | Deployed as Databricks App | `ModelServingUserCredentials()` — inherits user identity |
| **Standard SDK** | Local development, CLI | `WorkspaceClient()` — uses `~/.databrickscfg` or env vars |
| **`.pgpass` file** | Local dev with OAuth rotation | Standard PostgreSQL `.pgpass` for connection credentials |
| **Explicit credentials** | CI/CD, service accounts | `LAKEBASE_PG_USER` + `LAKEBASE_PG_PASSWORD` env vars |

Unity Catalog permissions are enforced at the database layer — the server does not bypass access controls.

---

## Known Limitations & Roadmap

The following gaps were identified comparing the MCP implementation against the latest Databricks Lakebase APIs (November 2026):

| # | Severity | Gap | Status |
|---|----------|-----|--------|
| GAP-1 | MEDIUM | CU spread validation uses 8 CU max — Databricks docs indicate 16 CU max spread | **Fixed in v0.3.0** — max spread updated to 16 CU |
| GAP-2 | LOW | Autoscaling min/max CU not validated against tier-specific constraints | **Fixed in v0.3.0** — tier-aware validation added |
| GAP-3 | HIGH | Migration tools are partial stubs — `prepare_migration` creates branch but doesn't execute DDL; `complete_migration(apply=true)` returns success without replaying DDL on production | **Fixed in v0.3.0** — migrations now execute DDL on branch and replay on production |
| GAP-4 | HIGH | No Synced Tables API support (Delta to Lakebase reverse sync) | **Fixed in v0.3.0** — synced tables tools added (on a path that did not exist; working since v0.6.2, see GAP-21) |
| GAP-5 | MEDIUM | No endpoint management tools (create/update/delete endpoints via REST API) | **Fixed in v0.3.0** — 4 endpoint management tools added |
| GAP-6 | MEDIUM | No credential/connection-string management via Lakebase REST API | **Fixed in v0.3.0** — `rotate_credentials` and `list_credentials` tools added |
| GAP-7 | LOW | Missing `pg_stat_replication` and `pg_stat_wal` monitoring queries | **Fixed in v0.3.0** — `replication_status` and `wal_statistics` tools added |
| GAP-8 | MEDIUM | SQL/tool governance only wired to query tools — branch, compute, and sync tools bypass governance checks | **Fixed in v0.3.0** — governance enforced on all tool categories |
| GAP-9 | HIGH | `get_connection_string` returns credentials in plaintext response — should redact or use short-lived tokens | **Fixed in v0.3.0** — passwords redacted by default, `show_password=true` opt-in |
| GAP-10 | LOW | No WAL-based CDC (`wal2delta`) monitoring integration | **Fixed in v0.3.0** — `cdc_monitor` tool added |
| GAP-11 | LOW | No project-level CRUD (create/delete projects via API) | **Fixed in v0.3.0** — `create_project` and `delete_project` tools added |
| GAP-12 | LOW | No Lakehouse Sync status polling via REST API | **Fixed in v0.3.0** — `get_synced_table_status` tool provides sync status polling |
| GAP-13 | HIGH | No Data API (REST) tools — tables only accessible via PostgreSQL wire protocol | **Fixed in v0.4.0** — 7 Data API tools added (GET/POST/PATCH/DELETE, OpenAPI, configure, status) |
| GAP-14 | HIGH | No role management tools — no way to create OAuth roles or configure Data API access | **Fixed in v0.4.0** — 4 role management tools added |
| GAP-15 | MEDIUM | No credential generation tool — users can't mint OAuth tokens for external tools | **Fixed in v0.4.0** — `generate_credential` tool added |
| GAP-16 | CRITICAL | `read_query` / `explain_query` ran stacked statements (`SELECT 1; COMMIT; DO $$ … $$`) and data-modifying CTEs, escaping the READ ONLY transaction in every profile | **Fixed in v0.6.0** — one statement per read call (enforced by the guard and by the server), unclassifiable statements denied, writes inside `WITH` and `SELECT INTO` classified |
| GAP-17 | HIGH | SQL built with f-string identifiers in `profile_table` and `lookup_features` | **Fixed in v0.6.0** (PR #1) — `psycopg.sql.Identifier` for every identifier |
| GAP-18 | HIGH | Errors raised while using a connection (e.g. statement timeout) surfaced as `RuntimeError: generator didn't stop after athrow()`; no fallback when the read replica is down | **Fixed in v0.6.0** (PR #1) — only connection acquisition is retried; reads fall back to the primary and return connections to the right pool |
| GAP-19 | MEDIUM | `pyyaml` missing from `requirements.txt` — on Databricks Apps a YAML governance file was silently ignored | **Fixed in v0.6.0** |
| GAP-20 | MEDIUM | No Postgres-side query tuning tools | **Added in v0.6.0** (PR #2) — slow queries, index usage, table scan stats (primary compute, counter window reported) |
| GAP-21 | HIGH | REST-backed tools (projects, branches, compute, endpoints, syncs, synced tables, Data API config, credentials) called `/api/2.0/lakebase/projects/…`, which returns 404 | **Fixed in v0.6.2** — rewritten on the public `WorkspaceClient().postgres` API (`/api/2.0/postgres/…`) and verified live; tools with no API were removed |
| GAP-22 | CRITICAL | HTTP transport answered only `/health`: the MCP app was mounted inside a wrapper (`/mcp` → 404, `/mcp/mcp` → 500 "Task group is not initialized") and `app_lifespan()` had the wrong signature, crashing every MCP session | **Fixed in v0.6.1** — FastMCP routes served directly, session manager and Lakebase pool started once at app startup; regression test `tests/test_unit/test_http_app.py` |
| GAP-23 | HIGH | `mcp>=1.9.0` was unpinned — fresh installs (e.g. Databricks Apps) resolve mcp 2.x, which removed `mcp.server.fastmcp`, so the server failed to start | **Fixed in v0.6.1** — `mcp>=1.9.0,<2`; also binds `DATABRICKS_APP_PORT` when set |
| GAP-24 | HIGH | On Databricks Apps the server had no Postgres credentials (`fe_sendauth: no password supplied`), so every SQL tool failed | **Fixed in v0.6.2** — `LAKEBASE_ENDPOINT` makes the server mint OAuth credentials for its service principal (see [Deploy](#option-a-databricks-apps-recommended)) |
| GAP-25 | MEDIUM | Data API client closed its HTTP client with a method httpx does not have, so every Data API call errored | **Fixed in v0.6.2** |

### Behavior changes in v0.6.2

- **Removed** (no Lakebase API exists for them): `lakebase_rotate_credentials`, `lakebase_list_credentials`, `lakebase_get_compute_metrics`, `lakebase_restart_compute`, `lakebase_list_synced_tables`. The `credential_management` category is gone. Use `lakebase_generate_credential` for short-lived OAuth tokens and `lakebase_update_endpoint(disabled=...)` to suspend a compute.
- `lakebase_create_sync` / `lakebase_list_syncs` now manage Lakebase → Delta change data feeds (schema-level CDF configurations); Delta → Lakebase uses the synced-table tools. Their inputs changed accordingly.
- Branch parameters default to the project's default branch (`production` / `main` still work); projects can be given by display name.
- `lakebase_delete_synced_table` now requires `confirm=true` (it drops the Postgres table); `lakebase_delete_endpoint` refuses read-write endpoints.
- `lakebase_create_db_role` and `lakebase_list_db_roles` use the roles API and need `project_name`.
- Requires `databricks-sdk>=0.171.0` and `psycopg-pool>=3.3.0`.

### Behavior changes in v0.6.0

- `lakebase_read_query` and `lakebase_explain_query` accept exactly one statement; `lakebase_execute_query` runs read-only batches one statement at a time.
- Transaction control (`BEGIN` / `COMMIT` / `ROLLBACK`) and `DO` blocks are denied in every SQL profile.
- `lakebase_lookup_features` quotes table, column, and key names: they are case-sensitive and must match the stored name (usually lowercase); expressions are no longer accepted.
- `lakebase_explain_query` refuses `analyze=true` on write statements and checks the inner SQL against the SQL profile.
- The `query_optimization` category is granted to the `read_only`, `analyst`, and `developer` tool profiles.

Full gap analysis with recommendations: [Confluence — Lakebase MCP Server](https://databricks.atlassian.net/wiki/spaces/FE/pages/6179390187)

---

## License

Apache 2.0
