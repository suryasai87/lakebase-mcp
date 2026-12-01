"""Lakebase -> Delta change data feed tools (lakebase_create_sync, lakebase_list_syncs).

Delta -> Lakebase is covered by the synced-table tools (server/tools/synced_tables.py).
These tools manage the other direction with Lakebase CDF configs (Beta): a CDF
config belongs to one Postgres database and replicates one Postgres schema,
continuously writing the change history of every table in it to Delta tables in a
Unity Catalog schema. Configs are immutable; each replicated table has a
read-only status (snapshotting, streaming, skipped or terminated).

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``):
create_cdf_config, list_cdf_configs and list_cdf_statuses.
"""
import json
from typing import Optional

from pydantic import BaseModel, Field, ConfigDict
from mcp.server.fastmcp import FastMCP
from databricks.sdk.service.postgres import CdfConfig
from server import lakebase_api as la
from server.utils.errors import handle_error
from server.governance.policy import GovernancePolicy

CDF_CONFIG_ID_PATTERN = r"^[a-z][a-z0-9_]{0,62}$"
DIRECTION = "lakebase_to_delta"


class CreateSyncInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch: Optional[str] = Field(
        default=None,
        description="Branch id to replicate from. Defaults to the project's default branch.",
    )
    postgres_database: str = Field(
        default="databricks_postgres", description="Postgres database that holds the schema"
    )
    postgres_schema: str = Field(
        ...,
        description="Postgres schema to replicate. Every table in it is included; one config per schema.",
    )
    target_catalog: str = Field(
        ..., description="Unity Catalog catalog the Delta tables are written to"
    )
    target_schema: str = Field(
        ...,
        description="Unity Catalog schema (in target_catalog) the Delta tables are written to; it must already exist",
    )
    cdf_config_id: Optional[str] = Field(
        default=None,
        description=(
            "Id for the config: lowercase letters, digits and underscores, starting with a "
            "letter (no hyphens). Defaults to the Postgres schema name."
        ),
        pattern=CDF_CONFIG_ID_PATTERN,
    )
    service_principal: Optional[str] = Field(
        default=None,
        description=(
            "Application id of the service principal that authorizes the ongoing writes to "
            "Unity Catalog. Defaults to the identity creating the config."
        ),
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the create operation (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class ListSyncsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch: Optional[str] = Field(
        default=None, description="Branch id. Defaults to the project's default branch."
    )
    postgres_database: Optional[str] = Field(
        default=None,
        description="Only list configs of this Postgres database (default: every database on the branch)",
    )
    include_table_status: bool = Field(
        default=True,
        description="Also list each replicated table's state (one extra API call per config)",
    )


def _cdf_config_summary(cfg, postgres_database: Optional[str] = None) -> dict:
    d = cfg.as_dict()
    name = d.get("name") or ""
    return {
        "cdf_config": d.get("cdf_config_id") or name.rsplit("/", 1)[-1],
        "name": name or None,
        "direction": DIRECTION,
        "postgres_database": postgres_database,
        "postgres_schema": d.get("postgres_schema"),
        "target_schema": f"{d.get('catalog')}.{d.get('schema')}",
        "service_principal": d.get("service_principal"),
        "created": d.get("create_time"),
    }


def _cdf_status_summary(status) -> dict:
    d = status.as_dict()
    return {
        "postgres_table": d.get("postgres_table"),
        "uc_table": d.get("uc_table"),
        "state": d.get("state"),
        "detail": d.get("status_detail"),
        "last_sync_time": d.get("last_sync_time"),
        "committed_lsn": d.get("committed_lsn"),
    }


def _collect_syncs(ws, branch: str, postgres_database: Optional[str], include_status: bool) -> list:
    """CDF configs (and optionally per-table statuses) for the databases on a branch."""
    syncs, matched = [], False
    for db in ws.postgres.list_databases(parent=branch):
        pg_db = db.status.postgres_database if db.status else None
        if postgres_database and pg_db != postgres_database:
            continue
        matched = True
        for cfg in ws.postgres.list_cdf_configs(parent=db.name):
            entry = _cdf_config_summary(cfg, pg_db)
            if include_status:
                try:
                    entry["tables"] = [
                        _cdf_status_summary(s) for s in ws.postgres.list_cdf_statuses(parent=cfg.name)
                    ]
                except Exception as e:  # one config's status must not hide the others
                    entry["tables_error"] = f"{type(e).__name__}: {e}"
            syncs.append(entry)
    if postgres_database and not matched:
        raise ValueError(f"Database '{postgres_database}' not found on {branch}.")
    return syncs


def register_sync_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_create_sync",
        annotations={
            "title": "Create Lakebase -> Delta Change Data Feed",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_sync(params: CreateSyncInput) -> str:
        """Replicate a Lakebase Postgres schema into Unity Catalog (Lakebase -> Delta).

        Creates a CDF config (Beta) that continuously writes the change history
        (inserts, updates, deletes) of every table in postgres_schema to Delta tables
        in target_catalog.target_schema, for analytics and ML on operational data.
        Existing rows are snapshotted first, then changes stream. The config is
        immutable: to change it, create a new one.

        Tables can be skipped (state CDF_STATE_SKIPPED with the reason in its detail),
        for example tables without REPLICA IDENTITY FULL when the config is created.
        Lakebase row-level security does not carry over to the Delta tables.

        For Delta -> Lakebase, use lakebase_create_synced_table instead."""
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_sync")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            database = await la.run(
                la.database_name, ws, params.project_name, params.branch, params.postgres_database
            )
            op = await la.run(
                ws.postgres.create_cdf_config,
                parent=database,
                cdf_config=CdfConfig(
                    catalog=params.target_catalog,
                    schema=params.target_schema,
                    postgres_schema=params.postgres_schema,
                    service_principal=params.service_principal,
                ),
                cdf_config_id=params.cdf_config_id,
            )
            result = await la.run(la.operation_result, op, params.wait_seconds)
            name = (result.get("result") or {}).get("name") or (
                f"{database}/cdf-configs/{params.cdf_config_id or params.postgres_schema}"
            )
            target = f"{params.target_catalog}.{params.target_schema}"
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "cdf_config": name,
                    "direction": DIRECTION,
                    "postgres_database": params.postgres_database,
                    "postgres_schema": params.postgres_schema,
                    "target_schema": target,
                    **result,
                    "message": (
                        f"Change data feed {params.postgres_database}.{params.postgres_schema} -> {target} "
                        + ("created" if result["done"] else "is being created")
                        + ". Use lakebase_list_syncs to see each table's state "
                        "(snapshotting, then streaming; skipped tables show the reason)."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_list_syncs",
        annotations={
            "title": "List Lakebase -> Delta Change Data Feeds",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_list_syncs(params: ListSyncsInput) -> str:
        """List the Lakebase -> Delta change data feeds (CDF configs) on a branch: source
        Postgres database and schema, target Unity Catalog schema, service principal and
        creation time, plus each replicated table's Delta table, state
        (CDF_STATE_SNAPSHOTTING, CDF_STATE_STREAMING, CDF_STATE_SKIPPED,
        CDF_STATE_TERMINATED), detail, last sync time and committed LSN.

        Delta -> Lakebase synced tables are not listed (the API has no list call);
        check them one by one with lakebase_get_sync_status."""
        try:
            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch)
            syncs = await la.run(
                _collect_syncs, ws, branch, params.postgres_database, params.include_table_status
            )
            return json.dumps(
                {
                    "project": branch.split("/branches/")[0],
                    "branch": branch,
                    "direction": DIRECTION,
                    "syncs": syncs,
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)
