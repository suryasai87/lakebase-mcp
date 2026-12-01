"""Branch-based schema migration tools: prepare on a branch, test, then apply or discard.

lakebase_prepare_migration forks the project's default (production) branch with
the public Lakebase Autoscaling API (``WorkspaceClient.postgres``), runs the DDL
on the new branch's read-write endpoint and leaves the branch for testing.
lakebase_complete_migration replays the same DDL on the default branch's
read-write endpoint and deletes the migration branch, or only deletes it.

Database connections log in with an OAuth token minted for the server's own
identity (``OAuthCredentialProvider``), so that identity needs a Postgres role
on the project; a new branch inherits the roles of the branch it was forked from.
"""
import asyncio
import json
import logging
import uuid
from datetime import timedelta
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from google.protobuf.duration_pb2 import Duration
from pydantic import BaseModel, Field, ConfigDict
from mcp.server.fastmcp import FastMCP
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import Branch, BranchSpec
from server import lakebase_api as la
from server.config import config
from server.credentials import OAuthCredentialProvider
from server.utils.errors import handle_error
from server.governance.policy import GovernancePolicy

logger = logging.getLogger(__name__)

PG_PORT = 5432
DEFAULT_DATABASE = "databricks_postgres"
MIGRATION_BRANCH_PREFIX = "migration-"


def _database(requested: Optional[str]) -> str:
    return requested or config.lakebase_database or DEFAULT_DATABASE


async def _connect(host: str, database: str, credentials: dict) -> psycopg.AsyncConnection:
    """Open an autocommit connection, retrying while a compute starts or wakes up."""
    attempts = max(1, config.scale_to_zero_retry_attempts)
    for attempt in range(attempts):
        try:
            return await psycopg.AsyncConnection.connect(
                host=host,
                port=PG_PORT,
                dbname=database,
                sslmode="require",
                connect_timeout=config.query_timeout_seconds,
                application_name="lakebase_mcp",
                autocommit=True,
                row_factory=dict_row,
                **credentials,
            )
        except psycopg.OperationalError as e:
            if attempt == attempts - 1:
                raise
            delay = min(
                config.scale_to_zero_retry_base_delay * (2**attempt),
                config.scale_to_zero_max_delay,
            )
            logger.warning(
                "Connecting to %s failed (attempt %d/%d, compute may be starting): %s. Retrying in %.1fs",
                host, attempt + 1, attempts, e, delay,
            )
            await asyncio.sleep(delay)


async def _execute_ddl(ws, endpoint: str, database: str, migration_sql: str) -> dict:
    """Run DDL on a branch through its compute endpoint.

    Without parameters psycopg sends the SQL as one simple query, so several
    ';'-separated statements run as a single implicit transaction unless the SQL
    contains its own transaction control.
    """
    ep = await la.run(ws.postgres.get_endpoint, name=endpoint)
    hosts = ep.status.hosts if ep.status else None
    host = hosts.host if hosts else None
    if not host:
        raise ValueError(f"{endpoint} has no host yet; its compute may still be provisioning.")
    credentials = await OAuthCredentialProvider(endpoint).kwargs()
    conn = await _connect(host, database, credentials)
    async with conn:
        async with conn.cursor() as cur:
            await cur.execute(migration_sql)
            affected = cur.rowcount if cur.rowcount and cur.rowcount >= 0 else 0
            status = cur.statusmessage
    logger.info("Executed migration DDL on %s (database %s): %s", endpoint, database, status)
    return {"endpoint": endpoint, "database": database, "status": status, "rows_affected": affected}


class PrepareMigrationInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    migration_sql: str = Field(
        ...,
        description="DDL migration SQL to apply (CREATE TABLE, ALTER TABLE, etc.)",
    )
    description: str = Field(
        default="", description="Human-readable description of the migration"
    )
    database: Optional[str] = Field(
        default=None,
        description="Postgres database to run the DDL in (default: LAKEBASE_DATABASE, else databricks_postgres)",
    )
    ttl_hours: Optional[int] = Field(
        default=24,
        description="Delete the migration branch automatically after this many hours (null = keep it)",
        ge=1,
        le=24 * 30,
    )
    wait_seconds: int = Field(
        default=180,
        description="Seconds to wait for the migration branch to be ready before running the DDL",
        ge=30,
        le=600,
    )


class CompleteMigrationInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    migration_branch: str = Field(
        ..., description="The migration branch id returned by lakebase_prepare_migration ('migration-...')"
    )
    migration_sql: str = Field(
        default="",
        description=(
            "The DDL to replay on the default (production) branch: the same SQL used in the "
            "prepare step. Required when apply=true."
        ),
    )
    database: Optional[str] = Field(
        default=None,
        description="Postgres database to run the DDL in (default: LAKEBASE_DATABASE, else databricks_postgres)",
    )
    apply: bool = Field(
        default=True,
        description="True = apply migration to production; False = discard",
    )


def register_migration_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_prepare_migration",
        annotations={
            "title": "Prepare Database Migration",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_prepare_migration(params: PrepareMigrationInput) -> str:
        """Prepare a database migration safely using Lakebase branching.

        This tool:
        1. Creates a temporary branch 'migration-<id>' from the project's default
           (production) branch; it expires after ttl_hours
        2. Applies the migration DDL on the branch's read-write endpoint
        3. Returns the branch for testing. Production is not changed.

        IMPORTANT: After this tool, test the migration on the branch
        (run queries, validate schema). Then use lakebase_complete_migration
        to apply to production or discard.

        This follows the Neon "prepare -> test -> commit" migration pattern.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_prepare_migration")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            production = await la.run(la.branch_name, ws, project, None)
            branch_id = f"{MIGRATION_BRANCH_PREFIX}{uuid.uuid4().hex[:8]}"
            branch = f"{project}/branches/{branch_id}"
            discard = (
                f"lakebase_complete_migration(migration_branch='{branch_id}', apply=false)"
            )

            # Step 1: fork the default branch.
            spec = BranchSpec(source_branch=production)
            if params.ttl_hours:
                spec.ttl = Duration()
                spec.ttl.FromTimedelta(timedelta(hours=params.ttl_hours))
            else:
                spec.no_expiry = True
            op = await la.run(
                ws.postgres.create_branch,
                parent=project,
                branch=Branch(spec=spec),
                branch_id=branch_id,
            )
            created = await la.run(la.operation_result, op, params.wait_seconds)
            if not created["done"]:
                return (
                    f"Error: Migration branch '{branch_id}' was still being created after "
                    f"{params.wait_seconds}s, so the DDL was not run. Discard it with {discard} "
                    "and retry with a larger wait_seconds."
                )
            logger.info("Created migration branch %s from %s", branch, production)

            # Step 2: run the DDL on the new branch.
            database = _database(params.database)
            try:
                endpoint = await la.run(la.endpoint_name, ws, project, branch)
                ddl_result = await _execute_ddl(ws, endpoint, database, params.migration_sql)
            except Exception as e:
                expiry = f" or let it expire in {params.ttl_hours} h" if params.ttl_hours else ""
                return (
                    f"{handle_error(e)}\nThe migration DDL was not applied on branch '{branch_id}'; "
                    f"production is unchanged. The branch was kept for inspection: discard it "
                    f"with {discard}{expiry}."
                )

            return json.dumps(
                {
                    "status": "prepared",
                    "migration_branch": branch_id,
                    "branch": branch,
                    "source_branch": production,
                    "project": project,
                    "endpoint": ddl_result["endpoint"],
                    "database": database,
                    "migration_sql": params.migration_sql,
                    "ddl_executed": True,
                    "ddl_result": ddl_result,
                    "description": params.description,
                    "expires_in_hours": params.ttl_hours,
                    "next_steps": [
                        f"Test the migration on branch '{branch_id}' "
                        f"(endpoint {ddl_result['endpoint']}, database {database})",
                        "Run queries to verify schema changes",
                        f"Call lakebase_complete_migration with migration_branch='{branch_id}', "
                        f"migration_sql='<same DDL>', and apply=true to apply",
                        "Or call with apply=false to discard the migration",
                    ],
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_complete_migration",
        annotations={
            "title": "Complete Database Migration",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_complete_migration(
        params: CompleteMigrationInput,
    ) -> str:
        """Complete a prepared migration — either apply it to production or discard it.

        If apply=true: the migration DDL is replayed on the project's default
        (production) branch, then the temporary migration branch is deleted.
        If apply=false: the temporary branch is deleted with no changes to production.

        Only branches created by lakebase_prepare_migration ('migration-...') that were
        forked from the default branch are accepted; the default branch and protected
        branches are never deleted.

        This is the commit step in the prepare -> test -> commit workflow.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_complete_migration")
            if not allowed:
                return f"Error: {error_msg}"
        branch_id = params.migration_branch.rsplit("/", 1)[-1]
        if not branch_id.startswith(MIGRATION_BRANCH_PREFIX):
            return (
                f"Error: '{params.migration_branch}' is not a migration branch "
                f"(ids from lakebase_prepare_migration start with '{MIGRATION_BRANCH_PREFIX}'). "
                "Use lakebase_delete_branch to delete other branches."
            )
        if params.apply and not params.migration_sql.strip():
            return (
                "Error: migration_sql is required when apply=true "
                "(pass the same DDL used in lakebase_prepare_migration)."
            )
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            production = await la.run(la.branch_name, ws, project, None)
            name = f"{project}/branches/{branch_id}"
            if params.migration_branch.startswith("projects/") and params.migration_branch != name:
                return f"Error: '{params.migration_branch}' is not a branch of {project}."
            try:
                branch = await la.run(ws.postgres.get_branch, name=name)
            except NotFound:
                return (
                    f"Error: Migration branch '{branch_id}' not found in {project}; it may "
                    "already have been completed, discarded or expired."
                )
            st = branch.status
            if name == production or (st and st.default):
                return "Error: Cannot complete a migration on the project's default branch."
            if st and st.is_protected:
                return f"Error: '{branch_id}' is a protected branch; it will not be deleted."

            if not params.apply:
                op = await la.run(ws.postgres.delete_branch, name=name)
                return json.dumps(
                    {
                        "status": "discarded",
                        "migration_branch": branch_id,
                        "operation": la.operation_id(op),
                        "message": f"Migration branch '{branch_id}' discarded. No changes applied.",
                    },
                    indent=2,
                )

            source = st.source_branch if st else None
            if source and source != production:
                return (
                    f"Error: '{branch_id}' was branched from {source}, not the default branch "
                    f"{production}; its migration will not be replayed on the default branch."
                )

            # Step 1: replay the DDL on the default (production) branch.
            database = _database(params.database)
            endpoint = await la.run(la.endpoint_name, ws, project, production)
            ddl_result = await _execute_ddl(ws, endpoint, database, params.migration_sql)
            logger.info("Replayed migration DDL from %s on %s", branch_id, production)

            # Step 2: clean up — delete the migration branch.
            try:
                op = await la.run(ws.postgres.delete_branch, name=name)
                branch_deleted, delete_operation = True, la.operation_id(op)
            except Exception as cleanup_err:
                branch_deleted, delete_operation = False, None
                logger.warning(
                    "Migration applied but deleting branch %s failed: %s", name, cleanup_err
                )

            return json.dumps(
                {
                    "status": "applied",
                    "migration_branch": branch_id,
                    "target_branch": production,
                    "ddl_executed": True,
                    "ddl_result": ddl_result,
                    "branch_deleted": branch_deleted,
                    "delete_operation": delete_operation,
                    "message": (
                        f"Migration from '{branch_id}' applied to the default branch. "
                        + (
                            "Migration branch is being deleted."
                            if branch_deleted
                            else "Migration branch still exists — delete it with lakebase_delete_branch."
                        )
                    ),
                },
                indent=2,
            )
        except Exception as e:
            return handle_error(e)
