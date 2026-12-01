"""Unit tests for the project tools (server/tools/instance.py) and LakebaseAuth credentials.

The workspace client is a MagicMock whose ``postgres`` methods return real SDK
dataclasses, so summaries are built from genuine ``as_dict()`` output.
"""
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import (
    Branch,
    BranchStatus,
    CreateProjectOperation,
    DatabaseCredential,
    DeleteProjectOperation,
    Endpoint,
    EndpointHosts,
    EndpointStatus,
    EndpointStatusState,
    EndpointType,
    Operation,
    Project,
    ProjectStatus,
)
from google.protobuf.timestamp_pb2 import Timestamp
from mcp.server.fastmcp import FastMCP

from server import lakebase_api as la
from server.tools import instance
from server.tools.instance import (
    CreateProjectInput,
    DeleteProjectInput,
    DescribeProjectInput,
    GetConnectionStringInput,
    ListProjectsInput,
    register_instance_tools,
)

PROJECT = "projects/p1"
DEFAULT_BRANCH = f"{PROJECT}/branches/br-default"
DEV_BRANCH = f"{PROJECT}/branches/dev"
HA_BRANCH = f"{PROJECT}/branches/ha"
TOKEN = "eyJ-secret-token-1234"
RW = EndpointType.ENDPOINT_TYPE_READ_WRITE
RO = EndpointType.ENDPOINT_TYPE_READ_ONLY


def _ts(seconds_from_now=0) -> Timestamp:
    ts = Timestamp()
    ts.FromSeconds(int(time.time()) + seconds_from_now)
    return ts


def _project(name, display, default_branch):
    return Project(
        name=name,
        project_id=name.split("/", 1)[1],
        create_time=_ts(-86400),
        status=ProjectStatus(
            display_name=display,
            default_branch=default_branch,
            owner="owner@example.com",
            pg_version=17,
        ),
    )


def _endpoint(branch, endpoint_id, ep_type, hosts):
    return Endpoint(
        name=f"{branch}/endpoints/{endpoint_id}",
        endpoint_id=endpoint_id,
        parent=branch,
        status=EndpointStatus(
            endpoint_type=ep_type,
            current_state=EndpointStatusState.ACTIVE,
            autoscaling_limit_min_cu=0.5,
            autoscaling_limit_max_cu=2.0,
            hosts=hosts,
        ),
    )


ENDPOINTS = {
    DEFAULT_BRANCH: [
        _endpoint(DEFAULT_BRANCH, "ro", RO, EndpointHosts(
            host="ep-ro.example.com", read_only_host="ep-ro.example.com",
            read_only_pooled_host="ep-ro-pooler.example.com")),
        _endpoint(DEFAULT_BRANCH, "primary", RW, EndpointHosts(
            host="ep-rw.example.com", read_write_pooled_host="ep-rw-pooler.example.com")),
    ],
    DEV_BRANCH: [
        _endpoint(DEV_BRANCH, "primary", RW, EndpointHosts(
            host="ep-dev.example.com", read_write_pooled_host="ep-dev-pooler.example.com")),
    ],
    HA_BRANCH: [
        _endpoint(HA_BRANCH, "primary", RW, EndpointHosts(
            host="ep-ha.example.com", read_write_pooled_host="ep-ha-pooler.example.com",
            read_only_host="ep-ha-ro.example.com",
            read_only_pooled_host="ep-ha-ro-pooler.example.com")),
    ],
}


def _ws():
    ws = MagicMock()
    projects = {
        PROJECT: _project(PROJECT, "My App DB", DEFAULT_BRANCH),
        "projects/p2": _project("projects/p2", "Other", "projects/p2/branches/production"),
    }
    branches = [
        Branch(name=DEFAULT_BRANCH, branch_id="br-default", parent=PROJECT,
               status=BranchStatus(default=True, is_protected=False)),
        Branch(name=DEV_BRANCH, branch_id="dev", parent=PROJECT,
               status=BranchStatus(default=False, is_protected=True, source_branch=DEFAULT_BRANCH)),
        Branch(name=HA_BRANCH, branch_id="ha", parent=PROJECT, status=BranchStatus(default=False)),
    ]
    all_endpoints = {ep.name: ep for eps in ENDPOINTS.values() for ep in eps}

    def get_project(name):
        if name not in projects:
            raise NotFound("no such project")
        return projects[name]

    def get_branch(name):
        for b in branches:
            if b.name == name:
                return b
        raise NotFound("no such branch")

    def get_endpoint(name):
        if name not in all_endpoints:
            raise NotFound("no such endpoint")
        return all_endpoints[name]

    ws.postgres.get_project.side_effect = get_project
    ws.postgres.list_projects.side_effect = lambda **kw: iter(projects.values())
    ws.postgres.get_branch.side_effect = get_branch
    ws.postgres.list_branches.side_effect = lambda parent: iter(branches)
    ws.postgres.list_endpoints.side_effect = lambda parent: iter(ENDPOINTS.get(parent, []))
    ws.postgres.get_endpoint.side_effect = get_endpoint
    ws.postgres.generate_database_credential.return_value = DatabaseCredential(
        token=TOKEN, expire_time=_ts(3600)
    )
    ws.current_user.me.return_value = SimpleNamespace(user_name="someone@example.com")
    return ws


def _tool(name, governance=None):
    mcp = FastMCP("test")
    register_instance_tools(mcp, governance)
    return mcp._tool_manager.get_tool(name).fn


async def _call(ws, name, params, governance=None):
    with patch.object(la, "client", return_value=ws):
        out = await _tool(name, governance)(params)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return out


class TestRegisteredTools:
    def test_credential_tools_removed(self):
        mcp = FastMCP("test")
        register_instance_tools(mcp)
        names = {t.name for t in mcp._tool_manager.list_tools()}
        assert names == {
            "lakebase_list_projects",
            "lakebase_describe_project",
            "lakebase_get_connection_string",
            "lakebase_create_project",
            "lakebase_delete_project",
        }
        assert not hasattr(instance, "RotateCredentialsInput")
        assert not hasattr(instance, "ListCredentialsInput")


class TestListProjects:
    async def test_compact_summaries(self):
        ws = _ws()
        out = await _call(ws, "lakebase_list_projects", ListProjectsInput())
        ws.postgres.list_projects.assert_called_once_with(show_deleted=None)
        assert out["count"] == 2
        first = out["projects"][0]
        assert first["project_id"] == "p1" and first["name"] == PROJECT
        assert first["display_name"] == "My App DB" and first["default_branch"] == DEFAULT_BRANCH
        assert first["owner"] == "owner@example.com" and first["pg_version"] == 17
        assert first["created"].endswith("Z")  # protobuf timestamps serialized as RFC 3339
        assert "deleted" not in first  # None fields are dropped

    async def test_filter_and_show_deleted(self):
        ws = _ws()
        out = await _call(
            ws, "lakebase_list_projects", ListProjectsInput(name_contains="app db", show_deleted=True)
        )
        ws.postgres.list_projects.assert_called_once_with(show_deleted=True)
        assert [p["project_id"] for p in out["projects"]] == ["p1"]

    async def test_api_error_is_handled(self):
        ws = _ws()
        ws.postgres.list_projects.side_effect = RuntimeError("boom")
        out = await _call(ws, "lakebase_list_projects", ListProjectsInput())
        assert isinstance(out, str) and "boom" in out


class TestDescribeProject:
    async def test_project_branches_and_endpoints(self):
        ws = _ws()
        out = await _call(
            ws, "lakebase_describe_project", DescribeProjectInput(project_name="My App DB")
        )
        ws.postgres.list_branches.assert_called_once_with(parent=PROJECT)
        listed = sorted(c.kwargs["parent"] for c in ws.postgres.list_endpoints.call_args_list)
        assert listed == sorted([DEFAULT_BRANCH, DEV_BRANCH, HA_BRANCH])
        assert out["project"]["name"] == PROJECT and out["project"]["display_name"] == "My App DB"
        by_id = {b["branch"]: b for b in out["branches"]}
        assert by_id["br-default"]["default"] is True and by_id["dev"]["protected"] is True
        eps = {e["endpoint"]: e for e in by_id["br-default"]["endpoints"]}
        assert eps["primary"]["type"] == "read_write" and eps["ro"]["type"] == "read_only"
        assert eps["primary"]["host"] == "ep-rw.example.com"
        assert eps["primary"]["pooled_host"] == "ep-rw-pooler.example.com"
        assert eps["primary"]["state"] == "ACTIVE" and eps["primary"]["max_cu"] == 2.0

    async def test_unknown_project(self):
        out = await _call(_ws(), "lakebase_describe_project", DescribeProjectInput(project_name="nope"))
        assert "not found" in out


class TestGetConnectionString:
    async def test_redacted_by_default_and_no_token_minted(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp-client-id")
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string", GetConnectionStringInput(project_name="p1")
        )
        ws.postgres.generate_database_credential.assert_not_called()
        ws.current_user.me.assert_not_called()
        assert out["host"] == "ep-rw.example.com"
        assert out["pooled_host"] == "ep-rw-pooler.example.com"
        assert out["user"] == "sp-client-id" and out["database"] == "databricks_postgres"
        assert out["port"] == 5432 and out["password"] == "****"
        assert out["connection_string"] == (
            "postgresql://sp-client-id:****@ep-rw.example.com:5432/databricks_postgres?sslmode=require"
        )
        assert out["pooled_connection_string"].startswith(
            "postgresql://sp-client-id:****@ep-rw-pooler.example.com:5432/"
        )
        assert out["endpoint"] == f"{DEFAULT_BRANCH}/endpoints/primary"
        assert out["branch"] == DEFAULT_BRANCH and out["compute_type"] == "primary"
        assert TOKEN not in json.dumps(out) and "warning" not in out

    async def test_show_password_mints_for_the_endpoint(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp-client-id")
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", branch_name="production", show_password=True),
        )
        ws.postgres.generate_database_credential.assert_called_once_with(
            endpoint=f"{DEFAULT_BRANCH}/endpoints/primary"
        )
        assert out["password"] == TOKEN and TOKEN in out["connection_string"]
        assert out["password_expires"].endswith("Z") and "PLAINTEXT" in out["warning"]

    async def test_legacy_redact_false_also_mints(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", redact=False),
        )
        ws.postgres.generate_database_credential.assert_called_once()
        assert out["password"] == TOKEN

    async def test_user_falls_back_to_current_user(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_CLIENT_ID", raising=False)
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", branch_name="dev", database="app db"),
        )
        assert out["user"] == "someone@example.com" and out["host"] == "ep-dev.example.com"
        assert out["connection_string"] == (
            "postgresql://someone%40example.com:****@ep-dev.example.com:5432/app%20db?sslmode=require"
        )

    async def test_replica_uses_read_only_endpoint(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", compute_type="replica", show_password=True),
        )
        assert out["host"] == "ep-ro.example.com" and out["pooled_host"] == "ep-ro-pooler.example.com"
        assert out["endpoint_type"] == "ENDPOINT_TYPE_READ_ONLY" and out["compute_type"] == "replica"
        ws.postgres.generate_database_credential.assert_called_once_with(
            endpoint=f"{DEFAULT_BRANCH}/endpoints/ro"
        )

    async def test_replica_via_readable_secondaries(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        out = await _call(
            _ws(), "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", branch_name="ha", compute_type="replica"),
        )
        assert out["host"] == "ep-ha-ro.example.com"
        assert out["pooled_host"] == "ep-ha-ro-pooler.example.com"
        assert out["compute_type"] == "replica"

    async def test_replica_missing(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        out = await _call(
            _ws(), "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", branch_name="dev", compute_type="replica"),
        )
        assert "no read-only endpoint" in out and "lakebase_create_read_replica" in out

    async def test_explicit_endpoint(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        ws = _ws()
        out = await _call(
            ws, "lakebase_get_connection_string",
            GetConnectionStringInput(project_name="p1", endpoint_name="ro"),
        )
        ws.postgres.get_endpoint.assert_called_once_with(name=f"{DEFAULT_BRANCH}/endpoints/ro")
        assert out["host"] == "ep-ro.example.com" and out["compute_type"] == "replica"

    def test_compute_type_validated(self):
        with pytest.raises(ValueError):
            GetConnectionStringInput(project_name="p1", compute_type="analytics")


class TestCreateProject:
    async def test_request_shape(self):
        ws = _ws()
        ws.postgres.create_project.return_value = CreateProjectOperation(
            MagicMock(), Operation(name="projects/new-proj/operations/op-1")
        )
        out = await _call(ws, "lakebase_create_project", CreateProjectInput(
            project_name="new-proj",
            display_name="New Project",
            pg_version=17,
            history_retention_days=14,
            min_cu=0.5,
            max_cu=4,
            suspend_timeout_seconds=300,
            default_branch="main",
            protect_default_branch=True,
            custom_tags={"team": "fe"},
            wait_seconds=0,
        ))
        kwargs = ws.postgres.create_project.call_args.kwargs
        assert kwargs["project_id"] == "new-proj"
        body = kwargs["project"].as_dict()
        assert body == {
            "initial_branch_spec": {"is_protected": True},
            "spec": {
                "custom_tags": [{"key": "team", "value": "fe"}],
                "default_branch": "projects/new-proj/branches/main",
                "default_endpoint_settings": {
                    "autoscaling_limit_max_cu": 4.0,
                    "autoscaling_limit_min_cu": 0.5,
                    "suspend_timeout_duration": "300s",
                },
                "display_name": "New Project",
                "history_retention_duration": f"{14 * 86400}s",
                "pg_version": 17,
            },
        }
        # The SDK's operation wrappers expose name() as a method; the output must hold the string.
        assert out["operation"] == "projects/new-proj/operations/op-1"
        assert out["status"] == "creating" and out["project"] == "projects/new-proj"

    async def test_minimal_request_and_no_suspension(self):
        ws = _ws()
        ws.postgres.create_project.return_value = SimpleNamespace(name="op")
        await _call(ws, "lakebase_create_project", CreateProjectInput(
            project_name="abc", no_suspension=True, wait_seconds=0
        ))
        body = ws.postgres.create_project.call_args.kwargs["project"].as_dict()
        assert body == {"spec": {"default_endpoint_settings": {"no_suspension": True}}}

        ws = _ws()
        ws.postgres.create_project.return_value = SimpleNamespace(name="op")
        await _call(ws, "lakebase_create_project", CreateProjectInput(
            project_name="abc", no_suspension=False, wait_seconds=0
        ))
        assert ws.postgres.create_project.call_args.kwargs["project"].as_dict() == {"spec": {}}

    async def test_waits_for_the_operation(self):
        ws = _ws()
        op = MagicMock()
        op.name = "projects/new-proj/operations/op-2"
        op.wait.return_value = _project("projects/new-proj", "New", "projects/new-proj/branches/production")
        ws.postgres.create_project.return_value = op
        out = await _call(ws, "lakebase_create_project", CreateProjectInput(
            project_name="new-proj", wait_seconds=30
        ))
        assert op.wait.call_args.args[0].timeout == timedelta(seconds=30)
        assert out["status"] == "created" and out["done"] is True
        assert out["result"]["name"] == "projects/new-proj"

    async def test_wait_timeout_reports_operation(self):
        ws = _ws()
        op = CreateProjectOperation(MagicMock(), Operation(name="projects/x1/operations/op-3"))
        ws.postgres.create_project.return_value = op
        with patch.object(CreateProjectOperation, "wait", side_effect=TimeoutError("Timed out")):
            out = await _call(ws, "lakebase_create_project", CreateProjectInput(
                project_name="x1x", wait_seconds=5
            ))
        assert out["status"] == "creating" and out["operation"] == "projects/x1/operations/op-3"

    @pytest.mark.parametrize("bad", ["ab", "Bad-Name", "1abc", "abc-", "a_b_c", "a" * 64])
    def test_project_id_validated(self, bad):
        with pytest.raises(ValueError):
            CreateProjectInput(project_name=bad)

    @pytest.mark.parametrize("good", ["abc", "my-proj-1", "a" * 63])
    def test_valid_project_ids(self, good):
        assert CreateProjectInput(project_name=good).project_name == good

    @pytest.mark.parametrize("kwargs", [
        {"no_suspension": True, "suspend_timeout_seconds": 300},
        {"min_cu": 4, "max_cu": 2},
        {"min_cu": 0.25},
        {"suspend_timeout_seconds": 30},
        {"history_retention_days": 36},
        {"default_branch": "Bad_Branch"},
    ])
    def test_spec_fields_validated(self, kwargs):
        with pytest.raises(ValueError):
            CreateProjectInput(project_name="abc", **kwargs)

    async def test_governance_denial(self):
        ws = _ws()
        gov = MagicMock()
        gov.check_tool_access.return_value = (False, "project_write is not allowed")
        out = await _call(
            ws, "lakebase_create_project", CreateProjectInput(project_name="abc"), governance=gov
        )
        assert out == "Error: project_write is not allowed"
        ws.postgres.create_project.assert_not_called()


class TestDeleteProject:
    async def test_requires_confirm(self):
        ws = _ws()
        out = await _call(ws, "lakebase_delete_project", DeleteProjectInput(project_name="p1"))
        assert "confirm=True" in out["error"]
        assert ws.postgres.method_calls == []

    async def test_soft_delete_by_display_name(self):
        ws = _ws()
        ws.postgres.delete_project.return_value = DeleteProjectOperation(
            MagicMock(), Operation(name="projects/p1/operations/op-9")
        )
        out = await _call(
            ws, "lakebase_delete_project", DeleteProjectInput(project_name="My App DB", confirm=True)
        )
        ws.postgres.delete_project.assert_called_once_with(name=PROJECT, purge=None)
        assert out["status"] == "deleting" and out["project"] == PROJECT
        assert out["operation"] == "projects/p1/operations/op-9" and out["purge"] is False

    async def test_purge(self):
        ws = _ws()
        ws.postgres.delete_project.return_value = SimpleNamespace(name="op")
        out = await _call(
            ws, "lakebase_delete_project",
            DeleteProjectInput(project_name="p1", confirm=True, purge=True),
        )
        ws.postgres.delete_project.assert_called_once_with(name=PROJECT, purge=True)
        assert "permanently" in out["message"]

    async def test_unknown_project_not_deleted(self):
        ws = _ws()
        out = await _call(
            ws, "lakebase_delete_project", DeleteProjectInput(project_name="nope", confirm=True)
        )
        assert "not found" in out
        ws.postgres.delete_project.assert_not_called()


class TestLakebaseAuthCredentials:
    def _auth(self, ws):
        from server.auth import LakebaseAuth

        auth = LakebaseAuth.__new__(LakebaseAuth)
        auth._ws = ws
        return auth

    async def test_defaults_to_read_write_endpoint_of_default_branch(self):
        ws = _ws()
        out = await self._auth(ws).generate_database_credential("p1")
        ws.postgres.generate_database_credential.assert_called_once_with(
            endpoint=f"{DEFAULT_BRANCH}/endpoints/primary"
        )
        assert out["token"] == TOKEN and out["endpoint"] == f"{DEFAULT_BRANCH}/endpoints/primary"
        assert out["expire_time"].endswith("Z")

    async def test_legacy_positional_arguments(self):
        ws = _ws()
        out = await self._auth(ws).generate_database_credential("My App DB", "dev", "primary")
        ws.postgres.generate_database_credential.assert_called_once_with(
            endpoint=f"{DEV_BRANCH}/endpoints/primary"
        )
        assert out["endpoint"] == f"{DEV_BRANCH}/endpoints/primary"

    def test_lakebase_credentials_method_removed(self):
        from server.auth import LakebaseAuth

        assert not hasattr(LakebaseAuth, "get_lakebase_credentials")
