"""Synced table tools: Unity Catalog (Delta) -> Lakebase.

A synced table is a read-only Postgres table that Databricks keeps up to date
from a Unity Catalog source table through a managed pipeline. It is also
registered in Unity Catalog under its three-part name, which doubles as the
Postgres location: ``{catalog}.{schema}.{table}`` -> Postgres table ``{table}``
in schema ``{schema}``. The reverse direction (Lakebase -> Delta) is the change
data feed tools in server/tools/sync.py.

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``):
create_synced_table, get_synced_table and delete_synced_table. The API has no
list call (the SDK has no method and GET /api/2.0/postgres/synced_tables is
rejected), so there is no list tool.
"""
import json
from typing import Optional

from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from mcp.server.fastmcp import FastMCP
from databricks.sdk.service.postgres import (
    NewPipelineSpec,
    SyncedTable,
    SyncedTableSyncedTableSpec,
    SyncedTableSyncedTableSpecSyncedTableSchedulingPolicy as SchedulingPolicy,
)
from server import lakebase_api as la
from server.utils.errors import handle_error
from server.governance.policy import GovernancePolicy

# Unity Catalog names cannot contain '.', '/' or whitespace.
_UC_PART = r"[^.\s/]+"
THREE_PART_NAME_PATTERN = rf"^{_UC_PART}\.{_UC_PART}\.{_UC_PART}$"
SYNCED_TABLE_NAME_PATTERN = rf"^(synced_tables/)?{_UC_PART}\.{_UC_PART}\.{_UC_PART}$"


def synced_table_name(table: str) -> str:
    """``catalog.schema.table`` (or ``synced_tables/...``) -> ``synced_tables/catalog.schema.table``."""
    return table if table.startswith("synced_tables/") else f"synced_tables/{table}"


def _synced_table_summary(t) -> dict:
    d = t.as_dict()
    spec, st = d.get("spec", {}), d.get("status", {})
    state = st.get("detailed_state") or ""
    return {
        "synced_table": d.get("name"),
        "uc_table_id": d.get("uid"),
        "source": spec.get("source_table_full_name"),
        "scheduling_policy": spec.get("scheduling_policy"),
        "primary_key_columns": spec.get("primary_key_columns"),
        "branch": spec.get("branch"),
        "postgres_database": spec.get("postgres_database"),
        "project": st.get("project"),
        "state": state or None,
        "online": state.startswith("SYNCED_TABLE_ONLINE"),
        "failed": "FAILED" in state,
        "message": st.get("message"),
        "pipeline_id": st.get("pipeline_id"),
        "provisioning_phase": st.get("provisioning_phase"),
        "unity_catalog_provisioning_state": st.get("unity_catalog_provisioning_state"),
        "last_sync_time": st.get("last_sync_time"),
        "last_processed_commit_version": st.get("last_processed_commit_version"),
        "last_sync": st.get("last_sync"),
        "ongoing_sync_progress": st.get("ongoing_sync_progress"),
        "created": d.get("create_time"),
    }


class CreateSyncedTableInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch: Optional[str] = Field(
        default=None,
        description="Branch id that holds the Postgres table. Defaults to the project's default branch.",
    )
    source_table_full_name: str = Field(
        ...,
        description="Source Unity Catalog table, three-part name 'catalog.schema.table'",
        pattern=THREE_PART_NAME_PATTERN,
    )
    target_catalog: str = Field(
        ...,
        description=(
            "Unity Catalog catalog to register the synced table in: a standard catalog, "
            "or the Lakebase catalog registered for this database"
        ),
    )
    target_schema: str = Field(
        ..., description="Schema name, used for both the Unity Catalog schema and the Postgres schema"
    )
    target_table: str = Field(
        ..., description="Table name, used for both the Unity Catalog table and the Postgres table"
    )
    postgres_database: str = Field(
        default="databricks_postgres",
        description="Postgres database to create the table in",
    )
    primary_key_columns: list[str] = Field(
        ...,
        min_length=1,
        description="Primary key column(s) used to insert/update rows in Postgres (at least one)",
    )
    scheduling_policy: SchedulingPolicy = Field(
        default=SchedulingPolicy.SNAPSHOT,
        description=(
            "SNAPSHOT: full copy on each pipeline run (works for any source, including "
            "materialized views). TRIGGERED: incremental updates when the pipeline is run. "
            "CONTINUOUS: streams changes. TRIGGERED and CONTINUOUS read the source table's "
            "change data feed."
        ),
    )
    timeseries_key: Optional[str] = Field(
        default=None, description="Column used to break ties between rows with the same primary key"
    )
    existing_pipeline_id: Optional[str] = Field(
        default=None,
        description="Add the table to this existing synced-table pipeline instead of creating a new one",
    )
    pipeline_storage_catalog: Optional[str] = Field(
        default=None,
        description="Standard UC catalog where a new pipeline stores checkpoints and event logs",
    )
    pipeline_storage_schema: Optional[str] = Field(
        default=None,
        description="UC schema (in pipeline_storage_catalog) for the new pipeline's intermediate files",
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the create operation (0 = return the operation at once)",
        ge=0,
        le=600,
    )

    @field_validator("scheduling_policy", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.upper() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _pipeline_choice(self):
        storage = (self.pipeline_storage_catalog, self.pipeline_storage_schema)
        if any(storage) and not all(storage):
            raise ValueError("Set both pipeline_storage_catalog and pipeline_storage_schema, or neither.")
        if self.existing_pipeline_id and any(storage):
            raise ValueError("Use either existing_pipeline_id or pipeline_storage_catalog/schema, not both.")
        return self


class DeleteSyncedTableInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(
        ..., description="Lakebase project id or display name the synced table belongs to"
    )
    table_name: str = Field(
        ...,
        description="Three-part Unity Catalog name of the synced table ('catalog.schema.table')",
        pattern=SYNCED_TABLE_NAME_PATTERN,
    )
    confirm: bool = Field(
        default=False,
        description=(
            "Must be true. Deleting DROPS the Postgres table and removes the synced table "
            "from Unity Catalog."
        ),
    )


class GetSyncStatusInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    table_name: str = Field(
        ...,
        description="Three-part Unity Catalog name of the synced table ('catalog.schema.table')",
        pattern=SYNCED_TABLE_NAME_PATTERN,
    )
    project_name: Optional[str] = Field(
        default=None,
        description="Optional Lakebase project id or display name; if given, the table must belong to it",
    )


def register_synced_table_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_create_synced_table",
        annotations={
            "title": "Create Synced Table",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_synced_table(params: CreateSyncedTableInput) -> str:
        """Create a Delta -> Lakebase synced table.

        Registers '{target_catalog}.{target_schema}.{target_table}' in Unity Catalog,
        creates the read-only Postgres table {target_schema}.{target_table} in the
        given database on the branch, and starts the managed pipeline that loads the
        source table and keeps it updated according to scheduling_policy. Postgres
        schema and database objects are created if missing.

        Requires SELECT on the source table and the right to create tables in the
        target catalog/schema. Use lakebase_get_sync_status to monitor the initial load."""
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_synced_table")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch)
            synced_table_id = f"{params.target_catalog}.{params.target_schema}.{params.target_table}"
            new_pipeline = None
            if params.pipeline_storage_catalog:
                new_pipeline = NewPipelineSpec(
                    storage_catalog=params.pipeline_storage_catalog,
                    storage_schema=params.pipeline_storage_schema,
                )
            spec = SyncedTableSyncedTableSpec(
                source_table_full_name=params.source_table_full_name,
                branch=branch,
                postgres_database=params.postgres_database,
                primary_key_columns=list(params.primary_key_columns),
                scheduling_policy=params.scheduling_policy,
                timeseries_key=params.timeseries_key,
                existing_pipeline_id=params.existing_pipeline_id,
                new_pipeline_spec=new_pipeline,
            )
            op = await la.run(
                ws.postgres.create_synced_table,
                synced_table=SyncedTable(spec=spec),
                synced_table_id=synced_table_id,
            )
            result = await la.run(la.operation_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "synced_table": synced_table_name(synced_table_id),
                    "source": params.source_table_full_name,
                    "postgres_table": f"{params.target_schema}.{params.target_table}",
                    "postgres_database": params.postgres_database,
                    "branch": branch,
                    "scheduling_policy": params.scheduling_policy.value,
                    **result,
                    "message": (
                        f"Synced table {params.source_table_full_name} -> {synced_table_id} "
                        + ("created" if result["done"] else "is being created")
                        + ". Use lakebase_get_sync_status to monitor the initial load."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_delete_synced_table",
        annotations={
            "title": "Delete Synced Table",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_delete_synced_table(params: DeleteSyncedTableInput) -> str:
        """Delete a synced table. This DROPS the Postgres table, removes the table from
        its sync pipeline and deletes it from Unity Catalog; the pipeline itself is
        deleted when no other synced table uses it. The source Delta table is not
        touched. Irreversible: requires confirm=true."""
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_delete_synced_table")
            if not allowed:
                return f"Error: {error_msg}"
        if not params.confirm:
            return (
                "Error: Deleting a synced table drops its Postgres table and removes it from "
                "Unity Catalog. Call again with confirm=true to proceed."
            )
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            name = synced_table_name(params.table_name)
            table = await la.run(ws.postgres.get_synced_table, name=name)
            owner = table.status.project if table.status else None
            if owner and owner != project:
                return f"Error: {name} belongs to {owner}, not {project}."
            op = await la.run(ws.postgres.delete_synced_table, name=name)
            return json.dumps(
                {
                    "status": "deleting",
                    "synced_table": name,
                    "project": project,
                    "operation": la.operation_id(op),
                    "message": (
                        f"Deleting {name}: its Postgres table is dropped and it is removed "
                        "from Unity Catalog. The source Delta table is unchanged."
                    ),
                },
                indent=2,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_get_sync_status",
        annotations={
            "title": "Get Sync Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_get_sync_status(params: GetSyncStatusInput) -> str:
        """Get the configuration and sync status of a Delta -> Lakebase synced table.

        Returns the source table, scheduling policy, primary keys, branch and database;
        state (e.g. SYNCED_TABLE_PROVISIONING_INITIAL_SNAPSHOT, SYNCED_TABLE_ONLINE_NO_PENDING_UPDATE,
        SYNCED_TABLE_ONLINE_PIPELINE_FAILED, SYNCED_TABLE_OFFLINE_FAILED) with its message;
        pipeline_id; last_sync (source Delta version and commit time, sync start/end time);
        last_processed_commit_version; and progress of a running sync.

        An ONLINE state means the Postgres table is readable, not that it is fresh:
        compare last_sync.sync_end_time with the source table's latest change."""
        try:
            ws = la.client()
            name = synced_table_name(params.table_name)
            table = await la.run(ws.postgres.get_synced_table, name=name)
            summary = _synced_table_summary(table)
            if params.project_name:
                project = await la.run(la.project_name, ws, params.project_name)
                if summary["project"] and summary["project"] != project:
                    return f"Error: {name} belongs to {summary['project']}, not {project}."
            return json.dumps(summary, indent=2, default=str)
        except Exception as e:
            return handle_error(e)
