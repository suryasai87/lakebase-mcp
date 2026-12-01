"""Reusable prompt templates for common Lakebase workflows."""
from mcp.server.fastmcp import FastMCP


def register_prompts(mcp: FastMCP):

    @mcp.prompt("lakebase_explore_database")
    async def explore_database() -> str:
        """Step-by-step guide for exploring a Lakebase database."""
        return """You are exploring a Databricks Lakebase PostgreSQL database. Follow these steps:

1. **List schemas**: Call lakebase_list_schemas to see available schemas
2. **List tables**: For each relevant schema, call lakebase_list_tables
3. **Describe key tables**: Call lakebase_describe_table for important tables
4. **Sample data**: Use lakebase_read_query with SELECT * FROM table LIMIT 10
5. **Profile data**: Call lakebase_profile_table for data quality overview
6. **Record insights**: Use lakebase_append_insight for notable findings

Always use lakebase_read_query (not lakebase_execute_query) for exploration to ensure read-only safety.
Read-only queries are automatically routed to the read replica if one is available."""

    @mcp.prompt("lakebase_safe_migration")
    async def safe_migration() -> str:
        """Guide for safely performing schema migrations using branching."""
        return """You are performing a safe database migration on Lakebase. Follow this workflow:

1. **Prepare**: Call lakebase_prepare_migration with your DDL SQL
   - This creates a temporary migration branch (expires after 24 hours by default)
     and applies the DDL there
2. **Inspect**: Review the prepare result. lakebase_read_query and lakebase_explain_query
   query the server's configured database, not the migration branch; to test against the
   branch, connect to it with lakebase_get_connection_string(branch_name=<migration branch>)
3. **Complete**: Call lakebase_complete_migration with apply=true to replay the DDL on the
   default branch, or apply=false to discard the migration branch

NEVER apply DDL directly to the production branch. Always use the branch workflow."""

    @mcp.prompt("lakebase_setup_sync")
    async def setup_sync() -> str:
        """Guide for setting up Delta <-> Lakebase data synchronization."""
        return """You are setting up data synchronization between the Databricks Lakehouse and Lakebase.

Common patterns:
- **Feature serving**: Sync ML feature tables from Delta -> Lakebase for low-latency serving
- **Operational analytics**: Sync transactional Lakebase data -> Delta for BI/ML
- **Real-time apps**: Continuous sync for live dashboards

Delta -> Lakebase (one table at a time):
1. Call lakebase_create_synced_table with the source UC table, primary key columns and a
   scheduling policy (SNAPSHOT, TRIGGERED or CONTINUOUS)
2. Monitor with lakebase_get_sync_status (ONLINE does not by itself mean the data is fresh)

Lakebase -> Delta (a whole Postgres schema, continuous change data feed):
1. Make sure the target Unity Catalog schema exists
2. Call lakebase_create_sync with the Postgres schema and the target catalog/schema
3. Monitor with lakebase_list_syncs. The Delta tables hold change history, so readers need a
   "latest row per primary key" view for current state"""

    @mcp.prompt("lakebase_data_api_setup")
    async def data_api_setup() -> str:
        """Guide for setting up and using the Lakebase Data API."""
        return """You are setting up the Lakebase Data API for REST-based access to tables.

The Data API provides a PostgREST-compatible REST interface to Lakebase tables,
authenticated with Databricks OAuth tokens.

Steps:
1. **Check status**: Call lakebase_data_api_status to verify the Data API is enabled
2. **Create roles**: Use lakebase_create_db_role for each identity (user/SP/group)
   - For service principals: use the application UUID, not the display name
   - Recommended: use a service principal, not the project owner
3. **Grant access**: Call lakebase_setup_data_api_access to grant:
   - Role to authenticator
   - Schema USAGE
   - Table privileges (SELECT, INSERT, UPDATE, DELETE)
4. **Configure settings**: Use lakebase_data_api_configure to set:
   - Exposed schemas (which schemas the API serves)
   - Max rows per response (paginate beyond this)
   - CORS origins (empty = allow all; list production domains)
   - OpenAPI endpoint (for client generation)
5. **Test access**: Use lakebase_data_api_get to query tables

Filter syntax (PostgREST operators):
  eq.value     — equals
  gte.5        — greater than or equal
  lte.100      — less than or equal
  neq.draft    — not equal
  like.*foo*   — pattern match
  in.(a,b,c)   — in set

Resource embedding (joins):
  select=id,name,orders(id,total)  — embed related orders

Pagination:
  limit=10&offset=20  — page through results

Read replicas: set use_replica=true to route reads to replicas (writes fail on replicas).

RLS: enable Row Level Security on tables for per-user data isolation.
  current_user returns the Databricks email in Lakebase."""

    @mcp.prompt("lakebase_autoscaling_tuning")
    async def autoscaling_tuning() -> str:
        """Guide for tuning Lakebase autoscaling and scale-to-zero settings."""
        return """You are tuning Lakebase compute autoscaling. Follow this workflow:

1. **Check current state**: Call lakebase_get_compute_status to see current CU, state, and config
2. **Review load**: Lakebase has no compute-metrics API, so read load from Postgres —
   lakebase_list_slow_queries and lakebase_table_scan_stats — and lakebase_performance_metrics for MCP-side latency
3. **Configure autoscaling**: Based on that load:
   - If CPU is consistently high -> increase min_cu
   - If memory pressure -> increase max_cu
   - If mostly idle -> reduce min_cu or enable scale-to-zero
4. **Set scale-to-zero**: Use lakebase_configure_scale_to_zero
   - Dev/test: enabled, 60s timeout
   - Staging: enabled, 300s timeout
   - Production: disabled (for lowest latency)
5. **Create read replica**: If read-heavy workload, use lakebase_create_read_replica
   to offload analytics queries from the primary compute

Rules:
- Each CU = 2 GB RAM + proportional CPU
- Max autoscaling spread: 16 CU (e.g., min=2, max=18)
- Scale-to-zero wake-up: ~hundreds of milliseconds"""
