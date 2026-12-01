"""Unit tests: sync (CDF), synced-table and migration tools against a mocked
``WorkspaceClient.postgres``. Requests are built from real SDK dataclasses and
long-running operations use the real SDK operation wrappers."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg
import pytest
from pydantic import ValidationError
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import (
    Branch,
    CdfConfig,
    CdfStatus,
    CreateBranchOperation,
    CreateCdfConfigOperation,
    CreateSyncedTableOperation,
    DeleteBranchOperation,
    DeleteSyncedTableOperation,
    Endpoint,
    EndpointType,
    NewPipelineSpec,
    Operation,
    SyncedTable,
    SyncedTableSyncedTableSpec,
    SyncedTableSyncedTableSpecSyncedTableSchedulingPolicy as SchedulingPolicy,
)
from mcp.server.fastmcp import FastMCP

from server import lakebase_api as la
from server.config import config
from server.tools import migration as migration_mod
from server.tools import synced_tables as synced_mod
from server.tools.migration import CompleteMigrationInput, PrepareMigrationInput
from server.tools.sync import CreateSyncInput, ListSyncsInput
from server.tools.synced_tables import (
    CreateSyncedTableInput,
    DeleteSyncedTableInput,
    GetSyncStatusInput,
)

PROJECT = "projects/p1"
DEFAULT_BRANCH = f"{PROJECT}/branches/br-default"
DB = f"{DEFAULT_BRANCH}/databases/db-1"
DB2 = f"{DEFAULT_BRANCH}/databases/db-2"
MIG_ID = "migration-abc12345"
MIG_BRANCH = f"{PROJECT}/branches/{MIG_ID}"


def _ws(extra_branches=None):
    """Mock workspace client: project p1 ('My App DB') with a default branch."""
    ws = MagicMock()
    branches = {DEFAULT_BRANCH: {"default": True}}
    branches.update(extra_branches or {})

    def get_project(name):
        if name != PROJECT:
            raise NotFound("no such project")
        return SimpleNamespace(name=PROJECT, status=SimpleNamespace(default_branch=DEFAULT_BRANCH))

    def get_branch(name):
        if name not in branches:
            raise NotFound("no such branch")
        return Branch.from_dict({"name": name, "status": branches[name]})

    def list_endpoints(parent):
        return [
            SimpleNamespace(name=f"{parent}/endpoints/ro", spec=None,
                            status=SimpleNamespace(endpoint_type=EndpointType.ENDPOINT_TYPE_READ_ONLY)),
            SimpleNamespace(name=f"{parent}/endpoints/primary", spec=None,
                            status=SimpleNamespace(endpoint_type=EndpointType.ENDPOINT_TYPE_READ_WRITE)),
        ]

    def get_endpoint(name):
        host = name.split("/branches/")[1].split("/")[0] + ".lakebase.example.com"
        return Endpoint.from_dict({"name": name, "status": {"hosts": {"host": host}}})

    ws.postgres.get_project.side_effect = get_project
    ws.postgres.list_projects.return_value = [
        SimpleNamespace(name=PROJECT, status=SimpleNamespace(display_name="My App DB")),
    ]
    ws.postgres.get_branch.side_effect = get_branch
    ws.postgres.list_endpoints.side_effect = list_endpoints
    ws.postgres.get_endpoint.side_effect = get_endpoint
    ws.postgres.list_databases.return_value = [
        SimpleNamespace(name=DB, status=SimpleNamespace(postgres_database="databricks_postgres")),
        SimpleNamespace(name=DB2, status=SimpleNamespace(postgres_database="appdb")),
    ]
    return ws


def _done(ws, response):
    """Make every polled operation finish with ``response``."""
    ws.postgres.get_operation.return_value = Operation(name="operations/x", done=True, response=response)


def _tool(name, governance=None):
    from server.tools.migration import register_migration_tools
    from server.tools.sync import register_sync_tools
    from server.tools.synced_tables import register_synced_table_tools

    mcp = FastMCP("test")
    register_sync_tools(mcp, governance)
    register_synced_table_tools(mcp, governance)
    register_migration_tools(mcp, governance)
    return mcp._tool_manager.get_tool(name).fn


async def _call(ws, name, params, governance=None):
    with patch.object(la, "client", return_value=ws):
        out = await _tool(name, governance)(params)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return out


DENY = SimpleNamespace(check_tool_access=lambda name: (False, f"{name} denied"))


# ---------------------------------------------------------------------------
# Synced tables (Delta -> Lakebase)
# ---------------------------------------------------------------------------

def _create_synced_params(**kw):
    base = dict(
        project_name="My App DB",
        source_table_full_name="main.gold.customers",
        target_catalog="main",
        target_schema="serving",
        target_table="customers",
        primary_key_columns=["customer_id"],
        wait_seconds=0,
    )
    base.update(kw)
    return CreateSyncedTableInput(**base)


class TestCreateSyncedTable:
    async def test_exact_request(self):
        ws = _ws()
        ws.postgres.create_synced_table.return_value = CreateSyncedTableOperation(
            ws.postgres, Operation(name="operations/st-1")
        )
        out = await _call(ws, "lakebase_create_synced_table",
                          _create_synced_params(scheduling_policy="triggered", timeseries_key="updated_at"))
        ws.postgres.create_synced_table.assert_called_once_with(
            synced_table=SyncedTable(spec=SyncedTableSyncedTableSpec(
                source_table_full_name="main.gold.customers",
                branch=DEFAULT_BRANCH,
                postgres_database="databricks_postgres",
                primary_key_columns=["customer_id"],
                scheduling_policy=SchedulingPolicy.TRIGGERED,
                timeseries_key="updated_at",
            )),
            synced_table_id="main.serving.customers",
        )
        assert out["status"] == "creating"
        assert out["operation"] == "operations/st-1"
        assert out["synced_table"] == "synced_tables/main.serving.customers"
        assert out["postgres_table"] == "serving.customers"
        assert out["scheduling_policy"] == "TRIGGERED"

    async def test_wait_returns_created_table_and_new_pipeline_spec(self):
        ws = _ws()
        ws.postgres.create_synced_table.return_value = CreateSyncedTableOperation(
            ws.postgres, Operation(name="operations/st-2")
        )
        _done(ws, {"name": "synced_tables/main.serving.customers"})
        out = await _call(ws, "lakebase_create_synced_table", _create_synced_params(
            branch="production", wait_seconds=30,
            pipeline_storage_catalog="main", pipeline_storage_schema="pipeline_meta",
        ))
        spec = ws.postgres.create_synced_table.call_args.kwargs["synced_table"].spec
        assert spec.scheduling_policy == SchedulingPolicy.SNAPSHOT  # default
        assert spec.new_pipeline_spec == NewPipelineSpec(storage_catalog="main", storage_schema="pipeline_meta")
        assert spec.existing_pipeline_id is None
        ws.postgres.get_operation.assert_called_with(name="operations/st-2")
        assert out["status"] == "created" and out["done"] is True
        assert out["result"]["name"] == "synced_tables/main.serving.customers"

    def test_input_validation(self):
        with pytest.raises(ValidationError):
            _create_synced_params(source_table_full_name="gold.customers")
        with pytest.raises(ValidationError):
            _create_synced_params(primary_key_columns=[])
        with pytest.raises(ValidationError):
            _create_synced_params(pipeline_storage_catalog="main")
        with pytest.raises(ValidationError):
            _create_synced_params(existing_pipeline_id="p-1", pipeline_storage_catalog="main",
                                  pipeline_storage_schema="s")

    async def test_governance_denied(self):
        ws = _ws()
        out = await _call(ws, "lakebase_create_synced_table", _create_synced_params(), governance=DENY)
        assert out.startswith("Error:") and "denied" in out
        ws.postgres.create_synced_table.assert_not_called()


class TestDeleteSyncedTable:
    async def test_requires_confirm(self):
        ws = _ws()
        out = await _call(ws, "lakebase_delete_synced_table",
                          DeleteSyncedTableInput(project_name="p1", table_name="main.serving.customers"))
        assert out.startswith("Error:") and "confirm=true" in out
        ws.postgres.get_synced_table.assert_not_called()
        ws.postgres.delete_synced_table.assert_not_called()

    async def test_deletes_after_project_check(self):
        ws = _ws()
        ws.postgres.get_synced_table.return_value = SyncedTable.from_dict(
            {"name": "synced_tables/main.serving.customers", "status": {"project": PROJECT}}
        )
        ws.postgres.delete_synced_table.return_value = DeleteSyncedTableOperation(
            ws.postgres, Operation(name="operations/del-st")
        )
        out = await _call(ws, "lakebase_delete_synced_table", DeleteSyncedTableInput(
            project_name="p1", table_name="main.serving.customers", confirm=True))
        ws.postgres.get_synced_table.assert_called_once_with(name="synced_tables/main.serving.customers")
        ws.postgres.delete_synced_table.assert_called_once_with(name="synced_tables/main.serving.customers")
        assert out["status"] == "deleting" and out["operation"] == "operations/del-st"

    async def test_refuses_other_projects_table(self):
        ws = _ws()
        ws.postgres.get_synced_table.return_value = SyncedTable.from_dict(
            {"name": "synced_tables/main.serving.customers", "status": {"project": "projects/other"}}
        )
        out = await _call(ws, "lakebase_delete_synced_table", DeleteSyncedTableInput(
            project_name="p1", table_name="synced_tables/main.serving.customers", confirm=True))
        assert out.startswith("Error:") and "projects/other" in out
        ws.postgres.delete_synced_table.assert_not_called()

    async def test_governance_denied(self):
        ws = _ws()
        out = await _call(ws, "lakebase_delete_synced_table", DeleteSyncedTableInput(
            project_name="p1", table_name="main.serving.customers", confirm=True), governance=DENY)
        assert out.startswith("Error:")
        ws.postgres.delete_synced_table.assert_not_called()


class TestGetSyncStatus:
    TABLE = {
        "name": "synced_tables/main.serving.customers",
        "uid": "uc-123",
        "spec": {
            "source_table_full_name": "main.gold.customers",
            "scheduling_policy": "TRIGGERED",
            "primary_key_columns": ["customer_id"],
            "branch": DEFAULT_BRANCH,
            "postgres_database": "databricks_postgres",
        },
        "status": {
            "detailed_state": "SYNCED_TABLE_ONLINE_NO_PENDING_UPDATE",
            "message": "Table is online.",
            "pipeline_id": "pipe-1",
            "project": PROJECT,
            "last_processed_commit_version": 42,
            "last_sync": {
                "delta_table_sync_info": {"delta_commit_version": 42},
                "sync_end_time": "2026-12-01T10:00:00Z",
            },
        },
    }

    async def test_status_summary(self):
        ws = _ws()
        ws.postgres.get_synced_table.return_value = SyncedTable.from_dict(self.TABLE)
        out = await _call(ws, "lakebase_get_sync_status",
                          GetSyncStatusInput(table_name="main.serving.customers"))
        ws.postgres.get_synced_table.assert_called_once_with(name="synced_tables/main.serving.customers")
        assert out["state"] == "SYNCED_TABLE_ONLINE_NO_PENDING_UPDATE"
        assert out["online"] is True and out["failed"] is False
        assert out["source"] == "main.gold.customers"
        assert out["pipeline_id"] == "pipe-1"
        assert out["last_processed_commit_version"] == 42
        assert out["last_sync"]["delta_table_sync_info"]["delta_commit_version"] == 42
        assert out["last_sync"]["sync_end_time"].startswith("2026-12-01T10:00:00")

    async def test_project_mismatch(self):
        ws = _ws()
        ws.postgres.get_synced_table.return_value = SyncedTable.from_dict(
            {**self.TABLE, "status": {**self.TABLE["status"], "project": "projects/other"}}
        )
        out = await _call(ws, "lakebase_get_sync_status",
                          GetSyncStatusInput(table_name="main.serving.customers", project_name="p1"))
        assert out.startswith("Error:") and "projects/other" in out

    async def test_not_found_is_reported(self):
        ws = _ws()
        ws.postgres.get_synced_table.side_effect = NotFound("Schema 'main.serving' does not exist.")
        out = await _call(ws, "lakebase_get_sync_status",
                          GetSyncStatusInput(table_name="main.serving.customers"))
        assert out.startswith("Error:") and "NotFound" in out


class TestListSyncedTablesRemoved:
    def test_tool_and_model_removed(self):
        mcp = FastMCP("t")
        synced_mod.register_synced_table_tools(mcp)
        names = {t.name for t in mcp._tool_manager.list_tools()}
        assert names == {"lakebase_create_synced_table", "lakebase_delete_synced_table",
                         "lakebase_get_sync_status"}
        assert not hasattr(synced_mod, "ListSyncedTablesInput")


# ---------------------------------------------------------------------------
# Sync = Lakebase -> Delta change data feed (CDF configs)
# ---------------------------------------------------------------------------

class TestCreateSync:
    async def test_exact_request(self):
        ws = _ws()
        ws.postgres.create_cdf_config.return_value = CreateCdfConfigOperation(
            ws.postgres, Operation(name="operations/cdf-1")
        )
        out = await _call(ws, "lakebase_create_sync", CreateSyncInput(
            project_name="My App DB", postgres_schema="public",
            target_catalog="main", target_schema="lakebase_mirror",
            cdf_config_id="app_public", wait_seconds=0,
        ))
        ws.postgres.list_databases.assert_called_once_with(parent=DEFAULT_BRANCH)
        ws.postgres.create_cdf_config.assert_called_once_with(
            parent=DB,
            cdf_config=CdfConfig(catalog="main", schema="lakebase_mirror", postgres_schema="public"),
            cdf_config_id="app_public",
        )
        assert out["status"] == "creating"
        assert out["operation"] == "operations/cdf-1"
        assert out["cdf_config"] == f"{DB}/cdf-configs/app_public"
        assert out["direction"] == "lakebase_to_delta"
        assert out["target_schema"] == "main.lakebase_mirror"

    async def test_other_database_service_principal_and_wait(self):
        ws = _ws()
        ws.postgres.create_cdf_config.return_value = CreateCdfConfigOperation(
            ws.postgres, Operation(name="operations/cdf-2")
        )
        _done(ws, {"name": f"{DB2}/cdf-configs/sales", "catalog": "main", "schema": "m",
                   "postgres_schema": "sales"})
        out = await _call(ws, "lakebase_create_sync", CreateSyncInput(
            project_name="p1", postgres_database="appdb", postgres_schema="sales",
            target_catalog="main", target_schema="m", service_principal="sp-app-id",
        ))
        ws.postgres.create_cdf_config.assert_called_once_with(
            parent=DB2,
            cdf_config=CdfConfig(catalog="main", schema="m", postgres_schema="sales",
                                 service_principal="sp-app-id"),
            cdf_config_id=None,
        )
        assert out["status"] == "created" and out["cdf_config"] == f"{DB2}/cdf-configs/sales"

    async def test_wait_timeout_reports_creating(self):
        ws = _ws()
        op = MagicMock(spec=CreateCdfConfigOperation)
        op.name.return_value = "operations/cdf-slow"
        op.wait.side_effect = TimeoutError("Timed out")
        ws.postgres.create_cdf_config.return_value = op
        out = await _call(ws, "lakebase_create_sync", CreateSyncInput(
            project_name="p1", postgres_schema="public", target_catalog="main",
            target_schema="m", wait_seconds=5))
        assert out["status"] == "creating" and out["operation"] == "operations/cdf-slow"
        assert out["message"].startswith("Change data feed")  # tool message wins over "Still running"
        assert op.wait.call_args.args[0].timeout == timedelta(seconds=5)

    def test_cdf_config_id_pattern(self):
        with pytest.raises(ValidationError):
            CreateSyncInput(project_name="p1", postgres_schema="public", target_catalog="main",
                            target_schema="m", cdf_config_id="has-hyphen")

    async def test_governance_denied(self):
        ws = _ws()
        out = await _call(ws, "lakebase_create_sync", CreateSyncInput(
            project_name="p1", postgres_schema="public", target_catalog="main", target_schema="m"),
            governance=DENY)
        assert out.startswith("Error:")
        ws.postgres.create_cdf_config.assert_not_called()


class TestListSyncs:
    def _with_configs(self, ws):
        ws.postgres.list_cdf_configs.side_effect = lambda parent: (
            [CdfConfig.from_dict({"name": f"{DB}/cdf-configs/public", "cdf_config_id": "public",
                                  "catalog": "main", "schema": "mirror", "postgres_schema": "public"})]
            if parent == DB else
            [CdfConfig.from_dict({"name": f"{DB2}/cdf-configs/sales", "catalog": "main",
                                  "schema": "sales_m", "postgres_schema": "sales"})]
        )

        def statuses(parent):
            if parent.endswith("/sales"):
                raise RuntimeError("status backend unavailable")
            return [CdfStatus.from_dict({
                "name": f"{parent}/cdf-statuses/orders", "postgres_table": "orders",
                "uc_table": "main.mirror.orders", "state": "CDF_STATE_STREAMING",
                "committed_lsn": "0/16B3748",
            })]

        ws.postgres.list_cdf_statuses.side_effect = statuses

    async def test_lists_configs_and_table_status(self):
        ws = _ws()
        self._with_configs(ws)
        out = await _call(ws, "lakebase_list_syncs", ListSyncsInput(project_name="p1"))
        ws.postgres.list_databases.assert_called_once_with(parent=DEFAULT_BRANCH)
        assert [c.kwargs["parent"] for c in ws.postgres.list_cdf_configs.call_args_list] == [DB, DB2]
        assert [c.kwargs["parent"] for c in ws.postgres.list_cdf_statuses.call_args_list] == [
            f"{DB}/cdf-configs/public", f"{DB2}/cdf-configs/sales"]
        assert out["project"] == PROJECT and out["branch"] == DEFAULT_BRANCH
        first, second = out["syncs"]
        assert first["cdf_config"] == "public" and first["postgres_database"] == "databricks_postgres"
        assert first["target_schema"] == "main.mirror"
        assert first["tables"] == [{
            "postgres_table": "orders", "uc_table": "main.mirror.orders",
            "state": "CDF_STATE_STREAMING", "detail": None, "last_sync_time": None,
            "committed_lsn": "0/16B3748",
        }]
        # One config's failing status call does not hide the others.
        assert second["cdf_config"] == "sales" and "tables" not in second
        assert "status backend unavailable" in second["tables_error"]

    async def test_filter_database_and_skip_status(self):
        ws = _ws()
        self._with_configs(ws)
        out = await _call(ws, "lakebase_list_syncs", ListSyncsInput(
            project_name="p1", postgres_database="appdb", include_table_status=False))
        ws.postgres.list_cdf_configs.assert_called_once_with(parent=DB2)
        ws.postgres.list_cdf_statuses.assert_not_called()
        assert [s["cdf_config"] for s in out["syncs"]] == ["sales"]

    async def test_unknown_database(self):
        ws = _ws()
        out = await _call(ws, "lakebase_list_syncs",
                          ListSyncsInput(project_name="p1", postgres_database="nope"))
        assert out.startswith("Error:") and "'nope' not found" in out


# ---------------------------------------------------------------------------
# Migration (branch + OAuth-authenticated DDL)
# ---------------------------------------------------------------------------

def _db_conn(execute_error=None, statusmessage="ALTER TABLE"):
    cur = MagicMock()
    cur.execute = AsyncMock(side_effect=execute_error)
    cur.rowcount = -1
    cur.statusmessage = statusmessage
    cur_cm = MagicMock()
    cur_cm.__aenter__ = AsyncMock(return_value=cur)
    cur_cm.__aexit__ = AsyncMock(return_value=False)
    conn = MagicMock()
    conn.cursor.return_value = cur_cm
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    return conn, cur


class _Db:
    """Patches OAuth credential minting and psycopg connect for migration tests."""

    def __init__(self, conn=None, connect_side_effect=None):
        self.conn, self.cur = conn or _db_conn()
        self.connect = AsyncMock(return_value=self.conn, side_effect=connect_side_effect)
        self.provider_cls = MagicMock()
        self.provider_cls.return_value.kwargs = AsyncMock(
            return_value={"user": "sp-client-id", "password": "oauth-token"})

    def __enter__(self):
        self._patches = [
            patch.object(migration_mod.psycopg.AsyncConnection, "connect", self.connect),
            patch.object(migration_mod, "OAuthCredentialProvider", self.provider_cls),
            patch.object(migration_mod.asyncio, "sleep", AsyncMock()),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


SQL = "ALTER TABLE users ADD COLUMN age INT"


class TestPrepareMigration:
    async def test_creates_branch_then_runs_ddl_with_oauth(self):
        ws = _ws()
        ws.postgres.create_branch.side_effect = lambda parent, branch, branch_id: CreateBranchOperation(
            ws.postgres, Operation(name=f"{parent}/branches/{branch_id}/operations/op-1"))
        _done(ws, {"name": "created-branch"})
        with patch.object(migration_mod.uuid, "uuid4", return_value=SimpleNamespace(hex="abc12345ffff")), _Db() as db:
            out = await _call(ws, "lakebase_prepare_migration", PrepareMigrationInput(
                project_name="My App DB", migration_sql=SQL, database="appdb"))

        kwargs = ws.postgres.create_branch.call_args.kwargs
        assert kwargs["parent"] == PROJECT and kwargs["branch_id"] == MIG_ID
        spec = kwargs["branch"].spec
        assert spec.source_branch == DEFAULT_BRANCH
        assert spec.ttl.ToSeconds() == 24 * 3600 and not spec.no_expiry
        ws.postgres.list_endpoints.assert_called_once_with(parent=MIG_BRANCH)
        endpoint = f"{MIG_BRANCH}/endpoints/primary"
        ws.postgres.get_endpoint.assert_called_once_with(name=endpoint)
        db.provider_cls.assert_called_once_with(endpoint)
        db.connect.assert_awaited_once()
        ckw = db.connect.call_args.kwargs
        assert ckw["host"] == f"{MIG_ID}.lakebase.example.com"
        assert ckw["dbname"] == "appdb" and ckw["port"] == 5432 and ckw["sslmode"] == "require"
        assert ckw["user"] == "sp-client-id" and ckw["password"] == "oauth-token"
        assert ckw["autocommit"] is True
        db.cur.execute.assert_awaited_once_with(SQL)
        ws.postgres.delete_branch.assert_not_called()
        assert out["status"] == "prepared" and out["migration_branch"] == MIG_ID
        assert out["branch"] == MIG_BRANCH and out["source_branch"] == DEFAULT_BRANCH
        assert out["endpoint"] == endpoint and out["ddl_result"]["status"] == "ALTER TABLE"

    async def test_default_database_and_no_expiry(self):
        ws = _ws()
        ws.postgres.create_branch.return_value = CreateBranchOperation(ws.postgres, Operation(name="op"))
        _done(ws, {})
        with patch.object(config, "lakebase_database", ""), _Db() as db:
            await _call(ws, "lakebase_prepare_migration", PrepareMigrationInput(
                project_name="p1", migration_sql=SQL, ttl_hours=None))
        assert ws.postgres.create_branch.call_args.kwargs["branch"].spec.no_expiry is True
        assert db.connect.call_args.kwargs["dbname"] == "databricks_postgres"

    async def test_connect_retries_while_compute_starts(self):
        ws = _ws()
        ws.postgres.create_branch.return_value = CreateBranchOperation(ws.postgres, Operation(name="op"))
        _done(ws, {})
        conn_cur = _db_conn()
        with _Db(conn=conn_cur,
                 connect_side_effect=[psycopg.OperationalError("could not connect"), conn_cur[0]]) as db:
            out = await _call(ws, "lakebase_prepare_migration",
                              PrepareMigrationInput(project_name="p1", migration_sql=SQL))
        assert db.connect.await_count == 2 and out["status"] == "prepared"

    async def test_branch_not_ready_skips_ddl(self):
        ws = _ws()
        op = MagicMock(spec=CreateBranchOperation)
        op.name.return_value = "operations/slow"
        op.wait.side_effect = TimeoutError("Timed out")
        ws.postgres.create_branch.return_value = op
        with _Db() as db:
            out = await _call(ws, "lakebase_prepare_migration",
                              PrepareMigrationInput(project_name="p1", migration_sql=SQL))
        assert out.startswith("Error:") and "still being created" in out and "apply=false" in out
        db.connect.assert_not_called()

    async def test_ddl_failure_keeps_branch_and_says_so(self):
        ws = _ws()
        ws.postgres.create_branch.return_value = CreateBranchOperation(ws.postgres, Operation(name="op"))
        _done(ws, {})
        conn = _db_conn(execute_error=psycopg.errors.SyntaxError("syntax error at or near \"ADDD\""))
        with _Db(conn=conn):
            out = await _call(ws, "lakebase_prepare_migration",
                              PrepareMigrationInput(project_name="p1", migration_sql="ALTER TABLE x ADDD y"))
        assert out.startswith("Error: SQL syntax error")
        assert "production is unchanged" in out and "apply=false" in out
        ws.postgres.delete_branch.assert_not_called()

    async def test_governance_denied(self):
        ws = _ws()
        out = await _call(ws, "lakebase_prepare_migration",
                          PrepareMigrationInput(project_name="p1", migration_sql=SQL), governance=DENY)
        assert out.startswith("Error:")
        ws.postgres.create_branch.assert_not_called()


class TestCompleteMigration:
    def _ws(self, **status):
        return _ws({MIG_BRANCH: {"source_branch": DEFAULT_BRANCH, **status}})

    async def test_apply_replays_on_default_branch_then_deletes(self):
        ws = self._ws()
        calls = []
        ws.postgres.delete_branch.side_effect = lambda name: (
            calls.append("delete") or DeleteBranchOperation(ws.postgres, Operation(name="operations/del-1")))
        with _Db() as db:
            db.cur.execute.side_effect = lambda sql: calls.append("ddl")
            out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, migration_sql=SQL, database="appdb"))
        ws.postgres.get_branch.assert_any_call(name=MIG_BRANCH)
        endpoint = f"{DEFAULT_BRANCH}/endpoints/primary"
        ws.postgres.list_endpoints.assert_called_once_with(parent=DEFAULT_BRANCH)
        db.provider_cls.assert_called_once_with(endpoint)
        assert db.connect.call_args.kwargs["host"] == "br-default.lakebase.example.com"
        db.cur.execute.assert_awaited_once_with(SQL)
        ws.postgres.delete_branch.assert_called_once_with(name=MIG_BRANCH)
        assert calls == ["ddl", "delete"]
        assert out["status"] == "applied" and out["branch_deleted"] is True
        assert out["target_branch"] == DEFAULT_BRANCH and out["delete_operation"] == "operations/del-1"

    async def test_ddl_failure_on_production_keeps_branch(self):
        ws = self._ws()
        with _Db(conn=_db_conn(execute_error=psycopg.errors.SyntaxError("bad"))):
            out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, migration_sql=SQL))
        assert out.startswith("Error:")
        ws.postgres.delete_branch.assert_not_called()

    async def test_branch_delete_failure_is_not_fatal(self):
        ws = self._ws()
        ws.postgres.delete_branch.side_effect = RuntimeError("boom")
        with _Db():
            out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, migration_sql=SQL))
        assert out["status"] == "applied" and out["branch_deleted"] is False
        assert "still exists" in out["message"]

    async def test_discard_deletes_branch_only(self):
        ws = self._ws()
        ws.postgres.delete_branch.return_value = DeleteBranchOperation(
            ws.postgres, Operation(name="operations/del-2"))
        with _Db() as db:
            out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, apply=False))
        ws.postgres.delete_branch.assert_called_once_with(name=MIG_BRANCH)
        db.connect.assert_not_called()
        assert out["status"] == "discarded" and out["operation"] == "operations/del-2"

    @pytest.mark.parametrize("kwargs, expected", [
        ({"migration_branch": "feature-auth", "apply": False}, "not a migration branch"),
        ({"migration_branch": MIG_ID, "apply": True, "migration_sql": "  "}, "migration_sql is required"),
        ({"migration_branch": f"projects/other/branches/{MIG_ID}", "apply": False}, "is not a branch of"),
        ({"migration_branch": "migration-gone0000", "apply": False}, "not found"),
    ])
    async def test_refusals_touch_nothing(self, kwargs, expected):
        ws = self._ws()
        with _Db() as db:
            out = await _call(ws, "lakebase_complete_migration",
                              CompleteMigrationInput(project_name="p1", **kwargs))
        assert out.startswith("Error:") and expected in out
        ws.postgres.delete_branch.assert_not_called()
        db.connect.assert_not_called()

    @pytest.mark.parametrize("status, expected", [
        ({"default": True}, "default branch"),
        ({"is_protected": True}, "protected"),
        ({"source_branch": f"{PROJECT}/branches/dev"}, "was branched from"),
    ])
    async def test_unsafe_branches_refused(self, status, expected):
        ws = self._ws(**status)
        with _Db() as db:
            out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, migration_sql=SQL))
        assert out.startswith("Error:") and expected in out
        ws.postgres.delete_branch.assert_not_called()
        db.connect.assert_not_called()

    async def test_governance_denied(self):
        ws = self._ws()
        out = await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
            project_name="p1", migration_branch=MIG_ID, apply=False), governance=DENY)
        assert out.startswith("Error:")
        ws.postgres.delete_branch.assert_not_called()

    async def test_no_fake_rest_calls(self):
        ws = self._ws()
        with _Db():
            await _call(ws, "lakebase_complete_migration", CompleteMigrationInput(
                project_name="p1", migration_branch=MIG_ID, migration_sql=SQL))
        ws.api_client.do.assert_not_called()
