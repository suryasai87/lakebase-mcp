"""Unit tests: compute + endpoint tools on the Lakebase Postgres API (w.postgres).

The workspace client is a MagicMock patched in via ``server.lakebase_api.client``;
endpoints and operations are real SDK objects so ``as_dict()`` and the operation
wrappers' ``name()`` method behave as in production.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from databricks.sdk.common.types.fieldmask import FieldMask
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import (
    CreateEndpointOperation,
    DeleteEndpointOperation,
    Endpoint,
    EndpointType,
    Operation,
    PostgresAPI,
    UpdateEndpointOperation,
)
from mcp.server.fastmcp import FastMCP

from server import lakebase_api as la
from server.tools import compute, endpoints

PROJECT = "projects/p1"
BRANCH = "projects/p1/branches/br-default"
DEV = "projects/p1/branches/dev"
RW = f"{BRANCH}/endpoints/primary"
RO = f"{BRANCH}/endpoints/analytics-ro"


def _endpoint(name=RW, ep_type="ENDPOINT_TYPE_READ_WRITE", min_cu=0.5, max_cu=2.0,
              timeout="7200s", group_max=1, with_spec=False):
    """A real Endpoint shaped like the live API response (status only, no spec)."""
    status = {
        "autoscaling_limit_min_cu": min_cu,
        "autoscaling_limit_max_cu": max_cu,
        "current_state": "ACTIVE",
        "disabled": False,
        "endpoint_id": name.rsplit("/", 1)[-1],
        "endpoint_type": ep_type,
        "group": {"enable_readable_secondaries": False, "max": group_max, "min": group_max},
        "hosts": {"host": "ep-x.database.cloud.databricks.com",
                  "read_write_pooled_host": "ep-x-pooler.database.cloud.databricks.com"},
        "last_active_time": "2026-12-01T20:18:14Z",
    }
    if timeout:
        status["suspend_timeout_duration"] = timeout
    d = {"name": name, "parent": name.rsplit("/endpoints/", 1)[0], "status": status,
         "create_time": "2026-02-21T01:36:05Z"}
    if with_spec:
        d["spec"] = {"endpoint_type": ep_type}
    return Endpoint.from_dict(d)


def _ws(endpoint_list=None):
    ws = MagicMock()

    def get_project(name):
        if name != PROJECT:
            raise NotFound("no such project")
        return SimpleNamespace(name=PROJECT, status=SimpleNamespace(default_branch=BRANCH))

    def get_branch(name):
        if name not in (BRANCH, DEV):
            raise NotFound("no such branch")
        return SimpleNamespace(name=name)

    by_name = {ep.name: ep for ep in (endpoint_list or [_endpoint(), _endpoint(RO, "ENDPOINT_TYPE_READ_ONLY")])}

    def get_endpoint(name):
        if name not in by_name:
            raise NotFound("endpoint id not found")
        return by_name[name]

    ws.postgres.get_project.side_effect = get_project
    ws.postgres.get_branch.side_effect = get_branch
    ws.postgres.list_projects.return_value = [
        SimpleNamespace(name=PROJECT, status=SimpleNamespace(display_name="My App DB")),
    ]
    ws.postgres.list_branches.return_value = [SimpleNamespace(name=BRANCH), SimpleNamespace(name=DEV)]
    ws.postgres.list_endpoints.side_effect = lambda parent: [
        ep for ep in by_name.values() if ep.name.startswith(parent + "/")
    ]
    ws.postgres.get_endpoint.side_effect = get_endpoint
    impl = MagicMock()
    ws.postgres.update_endpoint.return_value = UpdateEndpointOperation(impl, Operation(name="operations/upd-1"))
    ws.postgres.create_endpoint.return_value = CreateEndpointOperation(impl, Operation(name="operations/cre-1"))
    ws.postgres.delete_endpoint.return_value = DeleteEndpointOperation(impl, Operation(name="operations/del-1"))
    return ws


def _tool(name, governance=None):
    mcp = FastMCP("test")
    compute.register_compute_tools(mcp, governance)
    endpoints.register_endpoint_tools(mcp, governance)
    return mcp._tool_manager.get_tool(name).fn


async def _call(ws, tool, params, governance=None):
    with patch.object(la, "client", return_value=ws):
        return await _tool(tool, governance)(params)


def _update_kwargs(ws):
    ws.postgres.update_endpoint.assert_called_once()
    return ws.postgres.update_endpoint.call_args.kwargs


# ---------------------------------------------------------------------------
# Registered tool surface
# ---------------------------------------------------------------------------

def test_removed_tools_are_gone_and_rest_registered():
    mcp = FastMCP("test")
    compute.register_compute_tools(mcp)
    endpoints.register_endpoint_tools(mcp)
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert names == {
        "lakebase_get_compute_status", "lakebase_configure_autoscaling",
        "lakebase_configure_scale_to_zero", "lakebase_create_read_replica",
        "lakebase_list_endpoints", "lakebase_create_endpoint",
        "lakebase_update_endpoint", "lakebase_delete_endpoint",
    }
    assert not hasattr(compute, "GetComputeMetricsInput")
    assert not hasattr(compute, "RestartComputeInput")


def test_no_legacy_lakebase_rest_paths():
    import inspect

    for module in (compute, endpoints):
        src = inspect.getsource(module)
        assert "/api/2.0/lakebase" not in src and "api_client.do" not in src


# ---------------------------------------------------------------------------
# lakebase_get_compute_status
# ---------------------------------------------------------------------------

class TestComputeStatus:
    async def test_default_branch_lists_endpoints(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_get_compute_status",
                                     compute.GetComputeStatusInput(project_name="My App DB")))
        ws.postgres.list_endpoints.assert_called_once_with(parent=BRANCH)
        assert out["branch"] == BRANCH
        rw = next(e for e in out["endpoints"] if e["endpoint"] == "primary")
        assert rw["type"] == "read_write" and rw["state"] == "ACTIVE"
        assert (rw["min_cu"], rw["max_cu"]) == (0.5, 2.0) and rw["autoscaling"] is True
        assert rw["scale_to_zero"] is True and rw["suspend_timeout_seconds"] == 7200
        assert rw["host"].startswith("ep-x.") and rw["pooled_host"].startswith("ep-x-pooler")
        assert rw["last_active"] == "2026-12-01T20:18:14Z" and rw["disabled"] is False
        assert {e["type"] for e in out["endpoints"]} == {"read_write", "read_only"}

    async def test_single_endpoint_uses_get(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_get_compute_status", compute.GetComputeStatusInput(
            project_name="p1", branch_name="production", endpoint_name="primary")))
        ws.postgres.get_endpoint.assert_called_once_with(name=RW)
        ws.postgres.list_endpoints.assert_not_called()
        assert [e["name"] for e in out["endpoints"]] == [RW]

    async def test_no_suspension_reported(self):
        ws = _ws([_endpoint(timeout=None)])
        out = json.loads(await _call(ws, "lakebase_get_compute_status",
                                     compute.GetComputeStatusInput(project_name="p1")))
        ep = out["endpoints"][0]
        assert ep["scale_to_zero"] is False and ep["suspend_timeout_seconds"] is None

    async def test_branch_without_endpoints(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_get_compute_status",
                                     compute.GetComputeStatusInput(project_name="p1", branch_name="dev")))
        assert out["endpoints"] == [] and "no compute endpoints" in out["message"]

    async def test_unknown_branch_is_an_error(self):
        out = await _call(_ws(), "lakebase_get_compute_status",
                          compute.GetComputeStatusInput(project_name="p1", branch_name="nope"))
        assert out.startswith("Error:") and "not found" in out


# ---------------------------------------------------------------------------
# lakebase_configure_autoscaling
# ---------------------------------------------------------------------------

class TestConfigureAutoscaling:
    async def test_update_request(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=1, max_cu=8, wait_seconds=0)))
        kw = _update_kwargs(ws)
        assert kw["name"] == RW
        assert kw["update_mask"] == FieldMask(["spec.autoscaling_limit_min_cu", "spec.autoscaling_limit_max_cu"])
        spec = kw["endpoint"].spec
        assert (spec.autoscaling_limit_min_cu, spec.autoscaling_limit_max_cu) == (1, 8)
        assert spec.endpoint_type == EndpointType.ENDPOINT_TYPE_READ_WRITE
        assert kw["endpoint"].name == RW
        assert out["status"] == "configuring" and out["operation"] == "operations/upd-1"
        assert out["previous"] == {"min_cu": 0.5, "max_cu": 2.0}
        assert out["ram_range"] == "2 - 16 GB"

    async def test_wait_returns_new_state(self):
        ws = _ws()
        op = ws.postgres.update_endpoint.return_value
        op._impl.get_operation.return_value = Operation(
            name="operations/upd-1", done=True, response=_endpoint(min_cu=1, max_cu=8).as_dict())
        out = json.loads(await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=1, max_cu=8, wait_seconds=30)))
        assert out["status"] == "configured" and out["done"] is True
        assert out["endpoint_state"]["max_cu"] == 8

    async def test_wait_timeout_reports_still_running(self):
        ws = _ws()
        with patch.object(UpdateEndpointOperation, "wait", side_effect=TimeoutError("slow")):
            out = json.loads(await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
                project_name="p1", min_cu=1, max_cu=2, wait_seconds=5)))
        assert out["status"] == "configuring" and out["waited_seconds"] == 5

    async def test_named_read_replica(self):
        ws = _ws()
        await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", endpoint_name="analytics-ro", min_cu=1, max_cu=4, wait_seconds=0))
        kw = _update_kwargs(ws)
        assert kw["name"] == RO and kw["endpoint"].spec.endpoint_type == EndpointType.ENDPOINT_TYPE_READ_ONLY

    @pytest.mark.parametrize("min_cu,max_cu,tier,error", [
        (1, 20, None, "range too wide"),
        (8, 4, None, "must not exceed max_cu"),
        (1, 17, "standard", "standard tier limit of 16.0"),
        (20, 33, "premium", "premium tier limit of 32.0"),
    ])
    async def test_validation_rejects_before_any_call(self, min_cu, max_cu, tier, error):
        ws = _ws()
        out = await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=min_cu, max_cu=max_cu, tier=tier))
        assert out.startswith("Error:") and error in out
        ws.postgres.update_endpoint.assert_not_called()
        ws.postgres.get_endpoint.assert_not_called()

    async def test_api_ceiling_without_tier(self):
        ws = _ws()
        await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=48, max_cu=64, wait_seconds=0))
        assert _update_kwargs(ws)["endpoint"].spec.autoscaling_limit_max_cu == 64

    async def test_fixed_size(self):
        ws = _ws()
        bad = await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=2, max_cu=4, enable_autoscaling=False))
        assert "min_cu == max_cu" in bad
        ws.postgres.update_endpoint.assert_not_called()
        out = json.loads(await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=4, max_cu=4, enable_autoscaling=False, wait_seconds=0)))
        assert out["autoscaling_enabled"] is False

    def test_tier_case_insensitive(self):
        assert compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=1, max_cu=2, tier="Premium").tier == "premium"
        with pytest.raises(ValueError):
            compute.ConfigureAutoscalingInput(project_name="p1", min_cu=1, max_cu=2, tier="gold")

    @pytest.mark.parametrize("min_cu,max_cu", [(0.25, 1), (1, 64.5)])
    def test_pydantic_bounds(self, min_cu, max_cu):
        with pytest.raises(ValueError):
            compute.ConfigureAutoscalingInput(project_name="p1", min_cu=min_cu, max_cu=max_cu)

    async def test_governance_denies(self):
        gov = MagicMock()
        gov.check_tool_access.return_value = (False, "denied by policy")
        ws = _ws()
        out = await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", min_cu=1, max_cu=2), governance=gov)
        assert out == "Error: denied by policy"
        gov.check_tool_access.assert_called_with("lakebase_configure_autoscaling")
        ws.postgres.update_endpoint.assert_not_called()


# ---------------------------------------------------------------------------
# lakebase_configure_scale_to_zero
# ---------------------------------------------------------------------------

class TestConfigureScaleToZero:
    async def test_enable_sets_suspend_timeout(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_configure_scale_to_zero", compute.ConfigureScaleToZeroInput(
            project_name="p1", enabled=True, timeout_seconds=600, wait_seconds=0)))
        kw = _update_kwargs(ws)
        assert kw["name"] == RW
        assert kw["update_mask"] == FieldMask(["spec.suspend_timeout_duration"])
        spec = kw["endpoint"].spec
        assert spec.suspend_timeout_duration.ToSeconds() == 600 and spec.no_suspension is None
        assert kw["endpoint"].as_dict()["spec"]["suspend_timeout_duration"] == "600s"
        assert out["previous"] == {"scale_to_zero_enabled": True, "timeout_seconds": 7200}

    async def test_disable_sets_no_suspension(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_configure_scale_to_zero", compute.ConfigureScaleToZeroInput(
            project_name="p1", enabled=False, wait_seconds=0)))
        kw = _update_kwargs(ws)
        assert kw["update_mask"] == FieldMask(["spec.no_suspension"])
        spec = kw["endpoint"].spec
        assert spec.no_suspension is True and spec.suspend_timeout_duration is None
        assert out["scale_to_zero_enabled"] is False and out["timeout_seconds"] is None

    async def test_ha_endpoint_cannot_suspend(self):
        ws = _ws([_endpoint(group_max=2)])
        out = await _call(ws, "lakebase_configure_scale_to_zero", compute.ConfigureScaleToZeroInput(
            project_name="p1", enabled=True))
        assert out.startswith("Error:") and "HA endpoint" in out
        ws.postgres.update_endpoint.assert_not_called()

    @pytest.mark.parametrize("seconds", [59, 604801])
    def test_timeout_bounds(self, seconds):
        with pytest.raises(ValueError):
            compute.ConfigureScaleToZeroInput(project_name="p1", enabled=True, timeout_seconds=seconds)

    def test_week_long_timeout_allowed(self):
        assert compute.ConfigureScaleToZeroInput(
            project_name="p1", enabled=True, timeout_seconds=604800).timeout_seconds == 604800


# ---------------------------------------------------------------------------
# lakebase_create_read_replica / lakebase_create_endpoint
# ---------------------------------------------------------------------------

class TestCreateReadOnlyEndpoints:
    async def test_read_replica_request(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_create_read_replica", compute.CreateReadReplicaInput(
            project_name="p1", replica_name="reports-ro", min_cu=1, max_cu=4, wait_seconds=0)))
        kw = ws.postgres.create_endpoint.call_args.kwargs
        assert kw["parent"] == BRANCH and kw["endpoint_id"] == "reports-ro"
        spec = kw["endpoint"].spec
        assert spec.endpoint_type == EndpointType.ENDPOINT_TYPE_READ_ONLY
        assert (spec.autoscaling_limit_min_cu, spec.autoscaling_limit_max_cu) == (1, 4)
        assert spec.suspend_timeout_duration is None and spec.no_suspension is None
        assert "replace_existing" not in kw
        assert out["endpoint"] == f"{BRANCH}/endpoints/reports-ro"
        assert out["operation"] == "operations/cre-1" and out["status"] == "creating"

    async def test_read_replica_generated_id_and_suspension(self):
        ws = _ws()
        await _call(ws, "lakebase_create_read_replica", compute.CreateReadReplicaInput(
            project_name="p1", branch_name="dev", suspend_timeout_seconds=0, wait_seconds=0))
        kw = ws.postgres.create_endpoint.call_args.kwargs
        assert kw["parent"] == DEV
        assert kw["endpoint_id"].startswith("read-replica-")
        assert kw["endpoint"].spec.no_suspension is True

    async def test_read_replica_range_too_wide(self):
        ws = _ws()
        out = await _call(ws, "lakebase_create_read_replica", compute.CreateReadReplicaInput(
            project_name="p1", min_cu=0.5, max_cu=20))
        assert "range too wide" in out
        ws.postgres.create_endpoint.assert_not_called()

    async def test_create_endpoint_request(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_create_endpoint", endpoints.CreateEndpointInput(
            project_name="p1", endpoint_name="analytics-ro", branch="production",
            min_cu=0.5, max_cu=2, suspend_timeout_seconds=300, wait_seconds=0)))
        kw = ws.postgres.create_endpoint.call_args.kwargs
        assert kw["parent"] == BRANCH and kw["endpoint_id"] == "analytics-ro"
        spec = kw["endpoint"].spec
        assert spec.endpoint_type == EndpointType.ENDPOINT_TYPE_READ_ONLY
        assert spec.suspend_timeout_duration.ToSeconds() == 300
        assert out["type"] == "read_only" and out["status"] == "creating"

    async def test_create_endpoint_project_defaults(self):
        ws = _ws()
        await _call(ws, "lakebase_create_endpoint", endpoints.CreateEndpointInput(
            project_name="p1", endpoint_name="adhoc", wait_seconds=0))
        body = ws.postgres.create_endpoint.call_args.kwargs["endpoint"].as_dict()
        assert body == {"spec": {"endpoint_type": "ENDPOINT_TYPE_READ_ONLY"}}

    @pytest.mark.parametrize("bad", ["ab", "Analytics", "1st", "ends-", "under_score"])
    def test_endpoint_id_validated(self, bad):
        with pytest.raises(ValueError):
            endpoints.CreateEndpointInput(project_name="p1", endpoint_name=bad)

    async def test_create_endpoint_short_timeout(self):
        ws = _ws()
        out = await _call(ws, "lakebase_create_endpoint", endpoints.CreateEndpointInput(
            project_name="p1", endpoint_name="adhoc", suspend_timeout_seconds=30))
        assert out.startswith("Error:") and "between 60" in out
        ws.postgres.create_endpoint.assert_not_called()


# ---------------------------------------------------------------------------
# lakebase_list_endpoints / lakebase_update_endpoint / lakebase_delete_endpoint
# ---------------------------------------------------------------------------

class TestEndpointTools:
    async def test_list_all_branches(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_list_endpoints",
                                     endpoints.ListEndpointsInput(project_name="My App DB")))
        ws.postgres.list_branches.assert_called_once_with(parent=PROJECT)
        assert [c.kwargs["parent"] for c in ws.postgres.list_endpoints.call_args_list] == [BRANCH, DEV]
        assert sorted(e["endpoint"] for e in out["endpoints"]) == ["analytics-ro", "primary"]

    async def test_list_one_branch(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_list_endpoints",
                                     endpoints.ListEndpointsInput(project_name="p1", branch_name="dev")))
        ws.postgres.list_branches.assert_not_called()
        ws.postgres.list_endpoints.assert_called_once_with(parent=DEV)
        assert out["branches"] == [DEV] and out["endpoints"] == []

    async def test_update_only_given_fields(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name="primary", max_cu=4, scale_to_zero_timeout=0,
            disabled=True, wait_seconds=0)))
        kw = _update_kwargs(ws)
        assert kw["name"] == RW
        assert kw["update_mask"] == FieldMask(
            ["spec.autoscaling_limit_max_cu", "spec.no_suspension", "spec.disabled"])
        assert kw["endpoint"].as_dict()["spec"] == {
            "autoscaling_limit_max_cu": 4, "no_suspension": True, "disabled": True,
            "endpoint_type": "ENDPOINT_TYPE_READ_WRITE",
        }
        assert out["changes"] == {"max_cu": 4, "scale_to_zero_timeout": 0, "disabled": True}

    async def test_update_timeout_mask(self):
        ws = _ws()
        await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name=RO, scale_to_zero_timeout=900, wait_seconds=0))
        kw = _update_kwargs(ws)
        assert kw["name"] == RO and kw["update_mask"] == FieldMask(["spec.suspend_timeout_duration"])
        assert kw["endpoint"].spec.suspend_timeout_duration.ToSeconds() == 900

    async def test_update_validates_against_current_limits(self):
        ws = _ws([_endpoint(min_cu=2, max_cu=4)])
        out = await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name="primary", max_cu=20))
        assert "range too wide" in out
        out = await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name="primary", min_cu=8))
        assert "must not exceed max_cu" in out
        ws.postgres.update_endpoint.assert_not_called()

    async def test_update_nothing_and_short_timeout(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name="primary")))
        assert out["status"] == "no_change"
        out = await _call(ws, "lakebase_update_endpoint", endpoints.UpdateEndpointInput(
            project_name="p1", endpoint_name="primary", scale_to_zero_timeout=30))
        assert out.startswith("Error:")
        ws.postgres.update_endpoint.assert_not_called()

    async def test_delete_read_only(self):
        ws = _ws()
        out = json.loads(await _call(ws, "lakebase_delete_endpoint", endpoints.DeleteEndpointInput(
            project_name="p1", endpoint_name="analytics-ro")))
        ws.postgres.delete_endpoint.assert_called_once_with(name=RO)
        assert out["status"] == "deleting" and out["operation"] == "operations/del-1"

    @pytest.mark.parametrize("ep_type,word", [
        ("ENDPOINT_TYPE_READ_WRITE", "read-write"),
        (None, "unknown type"),
    ])
    async def test_delete_refuses_non_read_only(self, ep_type, word):
        rw_named_oddly = f"{BRANCH}/endpoints/custom"
        ws = _ws([_endpoint(rw_named_oddly, ep_type)])
        out = json.loads(await _call(ws, "lakebase_delete_endpoint", endpoints.DeleteEndpointInput(
            project_name="p1", endpoint_name="custom")))
        assert out["status"] == "refused" and word in out["message"]
        assert "disabled=true" in out["message"]
        ws.postgres.delete_endpoint.assert_not_called()

    async def test_delete_uses_spec_type_when_status_missing(self):
        ep = Endpoint.from_dict({"name": RO, "spec": {"endpoint_type": "ENDPOINT_TYPE_READ_ONLY"}})
        ws = _ws([ep])
        out = json.loads(await _call(ws, "lakebase_delete_endpoint", endpoints.DeleteEndpointInput(
            project_name="p1", endpoint_name="analytics-ro")))
        assert out["status"] == "deleting"

    @pytest.mark.parametrize("tool,params", [
        ("lakebase_create_endpoint", endpoints.CreateEndpointInput(project_name="p1", endpoint_name="abc")),
        ("lakebase_update_endpoint", endpoints.UpdateEndpointInput(project_name="p1", endpoint_name="primary", min_cu=1)),
        ("lakebase_delete_endpoint", endpoints.DeleteEndpointInput(project_name="p1", endpoint_name="analytics-ro")),
        ("lakebase_create_read_replica", compute.CreateReadReplicaInput(project_name="p1")),
        ("lakebase_configure_scale_to_zero", compute.ConfigureScaleToZeroInput(project_name="p1", enabled=False)),
    ])
    async def test_governance_on_writes(self, tool, params):
        gov = MagicMock()
        gov.check_tool_access.return_value = (False, "nope")
        ws = _ws()
        assert await _call(ws, tool, params, governance=gov) == "Error: nope"
        gov.check_tool_access.assert_called_with(tool)
        for m in ("create_endpoint", "update_endpoint", "delete_endpoint", "get_endpoint"):
            getattr(ws.postgres, m).assert_not_called()


# ---------------------------------------------------------------------------
# Wire level: real PostgresAPI over a fake api_client (exact HTTP request)
# ---------------------------------------------------------------------------

class TestWireRequests:
    def _ws(self):
        calls = []

        def do(method, path, query=None, body=None, headers=None):
            calls.append((method, path, query, body))
            if method == "GET":
                return _endpoint().as_dict()
            return {"name": "operations/wire-1", "done": False}

        api_client = MagicMock()
        api_client.do.side_effect = do
        api_client._cfg.workspace_id = None
        ws = MagicMock()
        ws.postgres = PostgresAPI(api_client)
        return ws, calls

    async def test_autoscaling_patch(self):
        ws, calls = self._ws()
        out = json.loads(await _call(ws, "lakebase_configure_autoscaling", compute.ConfigureAutoscalingInput(
            project_name="p1", endpoint_name=RW, min_cu=1, max_cu=4, wait_seconds=0)))
        assert calls[0][:2] == ("GET", f"/api/2.0/postgres/{RW}")
        method, path, query, body = calls[1]
        assert (method, path) == ("PATCH", f"/api/2.0/postgres/{RW}")
        assert query == {"update_mask": "spec.autoscaling_limit_min_cu,spec.autoscaling_limit_max_cu"}
        assert body["name"] == RW and body["spec"]["autoscaling_limit_min_cu"] == 1
        assert body["spec"]["autoscaling_limit_max_cu"] == 4
        # operation wrappers expose name() as a method; the tool must call it
        assert out["operation"] == "operations/wire-1"

    async def test_scale_to_zero_patch(self):
        ws, calls = self._ws()
        await _call(ws, "lakebase_configure_scale_to_zero", compute.ConfigureScaleToZeroInput(
            project_name="p1", endpoint_name=RW, enabled=True, timeout_seconds=120, wait_seconds=0))
        _, _, query, body = calls[1]
        assert query == {"update_mask": "spec.suspend_timeout_duration"}
        assert body["spec"]["suspend_timeout_duration"] == "120s"

    async def test_create_replica_post(self):
        ws, calls = self._ws()
        await _call(ws, "lakebase_create_read_replica", compute.CreateReadReplicaInput(
            project_name="p1", branch_name=BRANCH, replica_name="ro-1x", wait_seconds=0))
        method, path, query, body = calls[0]
        assert (method, path) == ("POST", f"/api/2.0/postgres/{BRANCH}/endpoints")
        assert query == {"endpoint_id": "ro-1x"}
        assert body == {"spec": {"endpoint_type": "ENDPOINT_TYPE_READ_ONLY",
                                 "autoscaling_limit_min_cu": 0.5, "autoscaling_limit_max_cu": 4}}

    async def test_delete_read_only(self):
        ws, calls = self._ws()
        api_client = ws.postgres._api

        def do(method, path, query=None, body=None, headers=None):
            calls.append((method, path, query, body))
            if method == "GET":
                return _endpoint(RO, "ENDPOINT_TYPE_READ_ONLY").as_dict()
            return {"name": "operations/wire-del", "done": False}

        api_client.do.side_effect = do
        out = json.loads(await _call(ws, "lakebase_delete_endpoint", endpoints.DeleteEndpointInput(
            project_name="p1", endpoint_name=RO)))
        assert calls[-1][:2] == ("DELETE", f"/api/2.0/postgres/{RO}")
        assert out["operation"] == "operations/wire-del"
