"""Unit tests for Lakebase API resource-name helpers and the branching tools."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import EndpointType
from mcp.server.fastmcp import FastMCP

from server import lakebase_api as la

PROJECT = "projects/p1"
DEFAULT_BRANCH = "projects/p1/branches/br-default"


def _ws():
    ws = MagicMock()

    def get_project(name):
        if name != PROJECT:
            raise NotFound("no such project")
        return SimpleNamespace(name=PROJECT, status=SimpleNamespace(default_branch=DEFAULT_BRANCH))

    def get_branch(name):
        if name not in (DEFAULT_BRANCH, "projects/p1/branches/dev", "projects/p1/branches/locked"):
            raise NotFound("no such branch")
        default = name == DEFAULT_BRANCH
        protected = name.endswith("/locked")
        return SimpleNamespace(
            name=name,
            status=SimpleNamespace(default=default, is_protected=protected),
        )

    ws.postgres.get_project.side_effect = get_project
    ws.postgres.get_branch.side_effect = get_branch
    ws.postgres.list_projects.return_value = [
        SimpleNamespace(name=PROJECT, status=SimpleNamespace(display_name="My App DB")),
        SimpleNamespace(name="projects/p2", status=SimpleNamespace(display_name="Other")),
    ]
    ws.postgres.list_endpoints.return_value = [
        SimpleNamespace(name=f"{DEFAULT_BRANCH}/endpoints/ro", spec=None,
                        status=SimpleNamespace(endpoint_type=EndpointType.ENDPOINT_TYPE_READ_ONLY)),
        SimpleNamespace(name=f"{DEFAULT_BRANCH}/endpoints/primary", spec=None,
                        status=SimpleNamespace(endpoint_type=EndpointType.ENDPOINT_TYPE_READ_WRITE)),
    ]
    ws.postgres.list_databases.return_value = [
        SimpleNamespace(name=f"{DEFAULT_BRANCH}/databases/db-1",
                        status=SimpleNamespace(postgres_database="databricks_postgres")),
    ]
    return ws


class TestResourceNames:
    def test_project_by_id_and_display_name(self):
        ws = _ws()
        assert la.project_name(ws, "p1") == PROJECT
        assert la.project_name(ws, "projects/p1") == PROJECT
        assert la.project_name(ws, "My App DB") == PROJECT

    def test_unknown_project(self):
        with pytest.raises(ValueError, match="not found"):
            la.project_name(_ws(), "nope")

    @pytest.mark.parametrize("alias", [None, "", "production", "main", "default"])
    def test_default_branch_aliases(self, alias):
        assert la.branch_name(_ws(), "p1", alias) == DEFAULT_BRANCH

    def test_explicit_branch_and_missing_branch(self):
        ws = _ws()
        assert la.branch_name(ws, "p1", "dev") == "projects/p1/branches/dev"
        with pytest.raises(ValueError, match="not found"):
            la.branch_name(ws, "p1", "nope")

    def test_read_write_endpoint_and_database(self):
        ws = _ws()
        assert la.endpoint_name(ws, "p1") == f"{DEFAULT_BRANCH}/endpoints/primary"
        assert la.endpoint_name(ws, "p1", None, "ro") == f"{DEFAULT_BRANCH}/endpoints/ro"
        assert la.database_name(ws, "p1") == f"{DEFAULT_BRANCH}/databases/db-1"


def _tools(ws):
    from server.tools.branching import register_branching_tools

    mcp = FastMCP("test")
    register_branching_tools(mcp)
    return lambda name: mcp._tool_manager.get_tool(name).fn


class TestBranchingTools:
    async def test_create_branch_request(self):
        from server.tools.branching import CreateBranchInput

        ws = _ws()
        ws.postgres.create_branch.return_value = SimpleNamespace(name="operations/op-1")
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(ws)("lakebase_create_branch")(
                CreateBranchInput(project_name="My App DB", branch_name="feature-x", wait_seconds=0)
            ))
        kwargs = ws.postgres.create_branch.call_args.kwargs
        assert kwargs["parent"] == PROJECT and kwargs["branch_id"] == "feature-x"
        assert kwargs["branch"].spec.source_branch == DEFAULT_BRANCH
        assert kwargs["branch"].spec.no_expiry is True
        assert out["operation"] == "operations/op-1" and out["status"] == "creating"

    async def test_create_branch_ttl(self):
        from server.tools.branching import CreateBranchInput

        ws = _ws()
        ws.postgres.create_branch.return_value = SimpleNamespace(name="operations/op-2")
        with patch.object(la, "client", return_value=ws):
            await _tools(ws)("lakebase_create_branch")(
                CreateBranchInput(project_name="p1", branch_name="tmp-x", ttl_hours=6, wait_seconds=0)
            )
        spec = ws.postgres.create_branch.call_args.kwargs["branch"].spec
        assert spec.ttl.ToSeconds() == 6 * 3600 and not spec.no_expiry

    def test_branch_id_validated(self):
        from server.tools.branching import CreateBranchInput

        with pytest.raises(ValueError):
            CreateBranchInput(project_name="p1", branch_name="Bad_Name")

    @pytest.mark.parametrize("branch,error", [
        ("br-default", "default branch"),
        ("locked", "protected branch"),
    ])
    async def test_delete_refuses_default_and_protected(self, branch, error):
        from server.tools.branching import DeleteBranchInput

        ws = _ws()
        with patch.object(la, "client", return_value=ws):
            out = await _tools(ws)("lakebase_delete_branch")(
                DeleteBranchInput(project_name="p1", branch_name=branch)
            )
        assert error in out
        ws.postgres.delete_branch.assert_not_called()

    async def test_delete_branch(self):
        from server.tools.branching import DeleteBranchInput

        ws = _ws()
        ws.postgres.delete_branch.return_value = SimpleNamespace(name="operations/op-3")
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(ws)("lakebase_delete_branch")(
                DeleteBranchInput(project_name="p1", branch_name="dev")
            ))
        ws.postgres.delete_branch.assert_called_once_with(name="projects/p1/branches/dev")
        assert out["status"] == "deleting"


class TestOperationResult:
    """SDK operation wrappers expose name() as a method and raise TimeoutError on wait."""

    @staticmethod
    def _op(wait_side_effect=None):
        from databricks.sdk.service import postgres as pg

        op = pg.CreateBranchOperation(MagicMock(), pg.Operation(name="projects/p1/operations/op-9"))
        op.wait = MagicMock(side_effect=wait_side_effect)
        return op

    def test_no_wait_returns_operation_name(self):
        assert la.operation_result(self._op()) == {"done": False, "operation": "projects/p1/operations/op-9"}

    def test_wait_timeout_is_still_running(self):
        out = la.operation_result(self._op(TimeoutError("timed out")), wait_seconds=5)
        assert out["done"] is False and out["operation"] == "projects/p1/operations/op-9"
        assert "Still running" in out["message"]

    def test_wait_success(self):
        op = self._op()
        op.wait = MagicMock(return_value=SimpleNamespace(as_dict=lambda: {"name": "projects/p1/branches/x"}))
        out = la.operation_result(op, wait_seconds=5)
        assert out == {"done": True, "operation": "projects/p1/operations/op-9",
                       "result": {"name": "projects/p1/branches/x"}}

    def test_operation_id_accepts_plain_attribute(self):
        assert la.operation_id(SimpleNamespace(name="ops/1")) == "ops/1"
