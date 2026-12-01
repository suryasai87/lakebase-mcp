"""Data API and role tools against a mocked Lakebase API (`WorkspaceClient.postgres`).

Asserts the exact SDK calls, update masks and Data API request URLs. No call
reaches a workspace, the Data API, or Postgres.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from databricks.sdk.common.types.fieldmask import FieldMask
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import (
    CreateDataApiOperation,
    CreateRoleOperation,
    DataApi,
    DataApiDataApiStatus,
    DatabaseCredential,
    EndpointType,
    OpenApiMode,
    Operation,
    Role,
    RoleAuthMethod,
    RoleIdentityType,
    RoleRoleStatus,
    UpdateDataApiOperation,
)
from google.protobuf.timestamp_pb2 import Timestamp
from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError

import server.data_api_client as dac
from server import lakebase_api as la
from server.tools import data_api as da
from server.tools import roles as rl

PROJECT = "projects/p1"
BRANCH = "projects/p1/branches/br-default"
DATABASE = f"{BRANCH}/databases/db-1"
DATA_API = f"{DATABASE}/data-api"
RW_ENDPOINT = f"{BRANCH}/endpoints/primary"
URL = "https://ep-rw.database.us-east-1.cloud.databricks.com/api/2.0/workspace/123/rest/databricks_postgres"
TOKEN = "tok-abcdefgh-0123456789"
SP_ID = "8c01cfb1-62a4-4fb5-9e1c-2d6c5e0f7a10"


def _ws(*, data_api=True, replica=False):
    ws = MagicMock()

    def get_project(name):
        if name != PROJECT:
            raise NotFound("no such project")
        return SimpleNamespace(name=PROJECT, status=SimpleNamespace(default_branch=BRANCH))

    def get_branch(name):
        if name != BRANCH:
            raise NotFound("no such branch")
        return SimpleNamespace(name=name)

    ws.postgres.get_project.side_effect = get_project
    ws.postgres.get_branch.side_effect = get_branch
    ws.postgres.list_projects.return_value = []
    endpoints = [
        SimpleNamespace(
            name=RW_ENDPOINT, spec=None,
            status=SimpleNamespace(
                endpoint_type=EndpointType.ENDPOINT_TYPE_READ_WRITE,
                hosts=SimpleNamespace(host="ep-rw.database.us-east-1.cloud.databricks.com"),
            ),
        )
    ]
    if replica:
        endpoints.insert(0, SimpleNamespace(
            name=f"{BRANCH}/endpoints/ro", spec=None,
            status=SimpleNamespace(
                endpoint_type=EndpointType.ENDPOINT_TYPE_READ_ONLY,
                hosts=SimpleNamespace(host="ep-ro.database.us-east-1.cloud.databricks.com"),
            ),
        ))
    ws.postgres.list_endpoints.return_value = endpoints
    ws.postgres.list_databases.return_value = [
        SimpleNamespace(name=f"{BRANCH}/databases/db-other",
                        status=SimpleNamespace(postgres_database="appdb")),
        SimpleNamespace(name=DATABASE, status=SimpleNamespace(postgres_database="databricks_postgres")),
    ]
    if data_api:
        ws.postgres.get_data_api.return_value = DataApi(
            name=DATA_API,
            parent=DATABASE,
            status=DataApiDataApiStatus(
                url=URL,
                db_schemas=["public"],
                available_schemas=["public", "api"],
                db_max_rows=500,
                openapi_mode=OpenApiMode.OPEN_API_MODE_DISABLED,
                db_aggregates_enabled=True,
            ),
        )
    else:
        ws.postgres.get_data_api.side_effect = NotFound("data api not enabled")
    expire = Timestamp()
    expire.FromJsonString("2026-12-01T19:00:00Z")
    ws.postgres.generate_database_credential.return_value = DatabaseCredential(
        token=TOKEN, expire_time=expire
    )
    return ws


def _tools(register, governance=None):
    mcp = FastMCP("test")
    register(mcp, governance)
    return lambda name: mcp._tool_manager.get_tool(name).fn


def _deny():
    gov = MagicMock()
    gov.check_tool_access.return_value = (False, "denied by test policy")
    return gov


@pytest.fixture
def ws():
    return _ws()


@pytest.fixture
def http(monkeypatch):
    """Route the Data API client's httpx traffic to an in-memory handler."""
    state = SimpleNamespace(requests=[], status=200, body=[{"id": 1}])

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        if state.status == 204:
            return httpx.Response(204)
        return httpx.Response(state.status, json=state.body)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        dac.httpx, "AsyncClient",
        lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw),
    )
    return state


def _no_legacy_calls(ws):
    """Nothing may go through the fake /api/2.0/lakebase/... paths any more."""
    ws.api_client.do.assert_not_called()


# --------------------------------------------------------------------- Data API


class TestDataApiClientResolution:
    async def test_get_uses_status_url_and_endpoint_credential(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(
                    project_name="p1", table="clients",
                    filters={"status": "eq.active"}, order="name.asc", limit=10,
                )
            ))
        ws.postgres.get_data_api.assert_called_once_with(name=DATA_API)
        ws.postgres.generate_database_credential.assert_called_once_with(endpoint=RW_ENDPOINT)
        ws.postgres.list_databases.assert_called_with(parent=BRANCH)
        _no_legacy_calls(ws)

        (req,) = http.requests
        assert req.method == "GET"
        assert str(req.url) == f"{URL}/public/clients?status=eq.active&order=name.asc&limit=10"
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        assert out == {"row_count": 1, "rows": [{"id": 1}], "routed_to": "primary"}

    async def test_database_name_selects_database(self, ws, http):
        ws.postgres.get_data_api.return_value = DataApi(
            name=f"{BRANCH}/databases/db-other/data-api",
            status=DataApiDataApiStatus(url=URL.replace("databricks_postgres", "appdb")),
        )
        with patch.object(la, "client", return_value=ws):
            await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="t", database_name="appdb")
            )
        ws.postgres.get_data_api.assert_called_once_with(name=f"{BRANCH}/databases/db-other/data-api")
        assert str(http.requests[0].url).endswith("/rest/appdb/public/t")

    async def test_replica_routes_to_read_only_endpoint_host(self, http):
        ws = _ws(replica=True)
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="clients", use_replica=True)
            ))
        assert str(http.requests[0].url) == (
            "https://ep-ro.database.us-east-1.cloud.databricks.com"
            "/api/2.0/workspace/123/rest/databricks_postgres/public/clients"
        )
        # The credential is still minted for the read-write endpoint.
        ws.postgres.generate_database_credential.assert_called_once_with(endpoint=RW_ENDPOINT)
        assert out["routed_to"] == "replica"

    async def test_replica_requested_without_one_falls_back(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="clients", use_replica=True)
            ))
        assert str(http.requests[0].url) == f"{URL}/public/clients"
        assert out["routed_to"] == "primary"

    async def test_not_enabled_stops_before_minting(self, http):
        ws = _ws(data_api=False)
        with patch.object(la, "client", return_value=ws):
            out = await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="clients")
            )
        assert "not enabled" in out and "lakebase_data_api_configure" in out
        ws.postgres.generate_database_credential.assert_not_called()
        assert http.requests == []

    async def test_http_error_is_formatted(self, ws, http):
        http.status, http.body = 403, {"message": "permission denied for table clients", "code": "42501"}
        with patch.object(la, "client", return_value=ws):
            out = await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="clients")
            )
        assert out.startswith("Error: Data API permission denied — permission denied for table clients")


class TestDataApiWrites:
    async def test_insert_posts_single_row(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_insert")(
                da.DataAPIInsertInput(project_name="p1", table="clients", rows=[{"name": "Alice"}])
            ))
        (req,) = http.requests
        assert req.method == "POST" and str(req.url) == f"{URL}/public/clients"
        assert json.loads(req.content) == {"name": "Alice"}
        assert req.headers["Prefer"] == "return=representation"
        assert out["status"] == "inserted" and out["rows_inserted"] == 1

    async def test_insert_posts_bulk_rows(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            await _tools(da.register_data_api_tools)("lakebase_data_api_insert")(
                da.DataAPIInsertInput(project_name="p1", table="clients",
                                      rows=[{"name": "A"}, {"name": "B"}])
            )
        assert json.loads(http.requests[0].content) == [{"name": "A"}, {"name": "B"}]

    async def test_update_patches_filtered_rows(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            await _tools(da.register_data_api_tools)("lakebase_data_api_update")(
                da.DataAPIUpdateInput(project_name="p1", table="clients", schema_name="api",
                                      filters={"id": "eq.5"}, data={"status": "done"})
            )
        (req,) = http.requests
        assert req.method == "PATCH" and str(req.url) == f"{URL}/api/clients?id=eq.5"
        assert json.loads(req.content) == {"status": "done"}
        assert req.headers["Prefer"] == "return=representation"

    async def test_delete_returns_deleted_rows(self, ws, http):
        http.body = [{"id": 5}]
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_delete")(
                da.DataAPIDeleteInput(project_name="p1", table="clients", filters={"id": "eq.5"})
            ))
        (req,) = http.requests
        assert req.method == "DELETE" and str(req.url) == f"{URL}/public/clients?id=eq.5"
        assert req.headers["Prefer"] == "return=representation"
        assert out == {"status": "deleted", "result": [{"id": 5}]}

    def test_update_and_delete_require_filters(self):
        with pytest.raises(ValidationError):
            da.DataAPIDeleteInput(project_name="p1", table="t", filters={})
        with pytest.raises(ValidationError):
            da.DataAPIUpdateInput(project_name="p1", table="t", filters={}, data={"a": 1})

    @pytest.mark.parametrize("tool,params", [
        ("lakebase_data_api_insert", da.DataAPIInsertInput(project_name="p1", table="t", rows=[{"a": 1}])),
        ("lakebase_data_api_update", da.DataAPIUpdateInput(project_name="p1", table="t",
                                                           filters={"id": "eq.1"}, data={"a": 1})),
        ("lakebase_data_api_delete", da.DataAPIDeleteInput(project_name="p1", table="t",
                                                           filters={"id": "eq.1"})),
        ("lakebase_data_api_configure", da.DataAPIConfigureInput(project_name="p1", max_rows=5)),
    ])
    async def test_governance_blocks_writes(self, ws, http, tool, params):
        with patch.object(la, "client", return_value=ws):
            out = await _tools(da.register_data_api_tools, _deny())(tool)(params)
        assert out == "Error: denied by test policy"
        assert http.requests == []
        ws.postgres.get_data_api.assert_not_called()
        ws.postgres.generate_database_credential.assert_not_called()

    async def test_path_segments_are_encoded(self, ws, http):
        with patch.object(la, "client", return_value=ws):
            await _tools(da.register_data_api_tools)("lakebase_data_api_get")(
                da.DataAPIGetInput(project_name="p1", table="x/../../admin?y=1")
            )
        assert http.requests[0].url.raw_path.decode().endswith("/public/x%2F..%2F..%2Fadmin%3Fy%3D1")

    async def test_openapi_schema_url(self, ws, http):
        http.body = {"openapi": "3.0.0"}
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_schema")(
                da.DataAPISchemaInput(project_name="p1")
            ))
        assert str(http.requests[0].url) == f"{URL}/openapi.json"
        assert out == {"openapi": "3.0.0"}


class TestDataApiConfigureAndStatus:
    async def test_enables_when_missing(self):
        ws = _ws(data_api=False)
        ws.postgres.create_data_api.return_value = CreateDataApiOperation(
            MagicMock(), Operation(name="operations/op-c")
        )
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_configure")(
                da.DataAPIConfigureInput(project_name="p1", exposed_schemas=["public", "api"],
                                         openapi_enabled=True, max_rows=0, wait_seconds=0)
            ))
        kwargs = ws.postgres.create_data_api.call_args.kwargs
        assert kwargs["parent"] == DATABASE
        assert kwargs["data_api"].as_dict() == {
            "spec": {"db_schemas": ["public", "api"], "openapi_mode": "OPEN_API_MODE_IGNORE_PRIVILEGES"}
        }
        ws.postgres.update_data_api.assert_not_called()
        assert out["status"] == "enabling" and out["operation"] == "operations/op-c"
        _no_legacy_calls(ws)

    async def test_update_mask_lists_only_changed_fields(self, ws):
        ws.postgres.update_data_api.return_value = SimpleNamespace(name="operations/op-u")
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_configure")(
                da.DataAPIConfigureInput(
                    project_name="p1",
                    exposed_schemas=["public", "api"],   # changed
                    max_rows=500,                        # unchanged
                    openapi_enabled=True,                # changed
                    server_timing_enabled=False,         # unchanged (unset = off)
                    cors_allowed_origins=["https://app.example.com"],  # changed
                    wait_seconds=0,
                )
            ))
        kwargs = ws.postgres.update_data_api.call_args.kwargs
        assert kwargs["name"] == DATA_API
        assert kwargs["update_mask"] == FieldMask(
            ["spec.db_schemas", "spec.server_cors_allowed_origins", "spec.openapi_mode"]
        )
        assert kwargs["update_mask"].ToJsonString() == (
            "spec.db_schemas,spec.server_cors_allowed_origins,spec.openapi_mode"
        )
        assert kwargs["data_api"].as_dict() == {
            "name": DATA_API,
            "spec": {
                "db_schemas": ["public", "api"],
                "openapi_mode": "OPEN_API_MODE_IGNORE_PRIVILEGES",
                "server_cors_allowed_origins": ["https://app.example.com"],
            },
        }
        ws.postgres.create_data_api.assert_not_called()
        assert out["update_mask"] == [
            "spec.db_schemas", "spec.server_cors_allowed_origins", "spec.openapi_mode"
        ]
        assert out["status"] == "configuring"

    async def test_max_rows_zero_clears_limit(self, ws):
        ws.postgres.update_data_api.return_value = SimpleNamespace(name="operations/op-m")
        with patch.object(la, "client", return_value=ws):
            await _tools(da.register_data_api_tools)("lakebase_data_api_configure")(
                da.DataAPIConfigureInput(project_name="p1", max_rows=0, wait_seconds=0)
            )
        kwargs = ws.postgres.update_data_api.call_args.kwargs
        assert kwargs["update_mask"] == FieldMask(["spec.db_max_rows"])
        assert "db_max_rows" not in kwargs["data_api"].as_dict()["spec"]

    async def test_no_change_makes_no_write(self, ws):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_configure")(
                da.DataAPIConfigureInput(project_name="p1", exposed_schemas=["public"],
                                         openapi_enabled=False)
            ))
        assert out["status"] == "no_change"
        ws.postgres.update_data_api.assert_not_called()
        ws.postgres.create_data_api.assert_not_called()

    async def test_waits_on_real_operation(self, ws):
        impl = MagicMock()
        impl.get_operation.return_value = Operation(
            name="operations/op-w", done=True,
            response={"name": DATA_API, "status": {"url": URL, "db_schemas": ["api"]}},
        )
        ws.postgres.update_data_api.return_value = UpdateDataApiOperation(
            impl, Operation(name="operations/op-w")
        )
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_configure")(
                da.DataAPIConfigureInput(project_name="p1", exposed_schemas=["api"], wait_seconds=30)
            ))
        impl.get_operation.assert_called_with(name="operations/op-w")
        assert out["status"] == "configured" and out["done"] is True
        assert out["operation"] == "operations/op-w"  # not a bound-method repr
        assert out["result"]["status"]["db_schemas"] == ["api"]

    def test_invalid_schema_name_rejected(self):
        with pytest.raises(ValidationError):
            da.DataAPIConfigureInput(project_name="p1", exposed_schemas=["public; drop"])

    async def test_status_reports_config(self, ws):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_status")(
                da.DataAPIStatusInput(project_name="p1")
            ))
        ws.postgres.get_data_api.assert_called_once_with(name=DATA_API)
        assert out["enabled"] is True and out["url"] == URL
        assert out["exposed_schemas"] == ["public"] and out["max_rows"] == 500
        assert out["openapi_mode"] == "OPEN_API_MODE_DISABLED"
        _no_legacy_calls(ws)

    async def test_status_when_disabled(self):
        ws = _ws(data_api=False)
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(da.register_data_api_tools)("lakebase_data_api_status")(
                da.DataAPIStatusInput(project_name="p1")
            ))
        assert out["enabled"] is False and out["database"] == DATABASE


# ------------------------------------------------------------------------ Roles


class TestGenerateCredential:
    async def test_default_read_write_endpoint(self, ws):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_generate_credential")(
                rl.GenerateCredentialInput(project_name="p1")
            ))
        ws.postgres.generate_database_credential.assert_called_once_with(endpoint=RW_ENDPOINT)
        _no_legacy_calls(ws)
        assert out["endpoint"] == RW_ENDPOINT
        assert out["token"] == "tok-...6789" and TOKEN not in json.dumps(out)
        assert out["expire_time"] == "2026-12-01T19:00:00Z"

    async def test_explicit_branch_alias_endpoint_and_unredacted(self, ws):
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_generate_credential")(
                rl.GenerateCredentialInput(project_name="p1", branch_name="production",
                                           endpoint_name="ro", redact=False)
            ))
        ws.postgres.generate_database_credential.assert_called_once_with(
            endpoint=f"{BRANCH}/endpoints/ro"
        )
        assert out["token"] == TOKEN and "warning" in out


class TestCreateDbRole:
    async def test_api_creates_oauth_identity_role(self, ws):
        impl = MagicMock()
        ws.postgres.create_role.return_value = CreateRoleOperation(
            impl, Operation(name="operations/op-r")
        )
        pool = MagicMock(execute_query=AsyncMock())
        with patch.object(la, "client", return_value=ws), patch.object(rl, "pool", pool):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_create_db_role")(
                rl.CreateDBRoleInput(project_name="p1", identity_name=SP_ID,
                                     identity_type="SERVICE_PRINCIPAL", wait_seconds=0)
            ))
        kwargs = ws.postgres.create_role.call_args.kwargs
        assert kwargs["parent"] == BRANCH
        assert kwargs["role_id"] == f"sp-{SP_ID}"
        assert kwargs["role"].as_dict() == {
            "spec": {
                "postgres_role": SP_ID,
                "identity_type": "SERVICE_PRINCIPAL",
                "auth_method": "LAKEBASE_OAUTH_V1",
            }
        }
        pool.execute_query.assert_not_called()
        _no_legacy_calls(ws)
        assert out["status"] == "creating" and out["operation"] == "operations/op-r"
        assert out["role"] == f"{BRANCH}/roles/sp-{SP_ID}"

    @pytest.mark.parametrize("identity,kind,role_id", [
        ("Alice.Smith@example.com", "USER", "user-alice-smith-example-com"),
        ("Data Engineers", "GROUP", "group-data-engineers"),
        (SP_ID, "SERVICE_PRINCIPAL", f"sp-{SP_ID}"),
        ("x" * 80, "USER", "user-" + "x" * 58),
    ])
    def test_role_id_slug_matches_api_pattern(self, identity, kind, role_id):
        import re

        slug = rl._role_id_for(identity, kind)
        assert slug == role_id
        assert re.fullmatch(rl.ROLE_ID_PATTERN, slug)

    def test_explicit_role_id_validated_and_project_required(self):
        with pytest.raises(ValidationError):
            rl.CreateDBRoleInput(project_name="p1", identity_name=SP_ID,
                                 identity_type="SERVICE_PRINCIPAL", role_id=SP_ID)
        with pytest.raises(ValidationError, match="project_name is required"):
            rl.CreateDBRoleInput(identity_name=SP_ID, identity_type="SERVICE_PRINCIPAL")

    async def test_api_role_id_override(self, ws):
        ws.postgres.create_role.return_value = SimpleNamespace(name="operations/op-r2")
        with patch.object(la, "client", return_value=ws):
            await _tools(rl.register_role_tools)("lakebase_create_db_role")(
                rl.CreateDBRoleInput(project_name="p1", identity_name="team-a", identity_type="GROUP",
                                     role_id="grp-team-a", wait_seconds=0)
            )
        kwargs = ws.postgres.create_role.call_args.kwargs
        assert kwargs["role_id"] == "grp-team-a"
        assert kwargs["role"].spec.identity_type is RoleIdentityType.GROUP
        assert kwargs["role"].spec.auth_method is RoleAuthMethod.LAKEBASE_OAUTH_V1

    async def test_sql_method_uses_databricks_create_role(self, ws):
        pool = MagicMock(execute_query=AsyncMock(return_value=[]))
        with patch.object(la, "client", return_value=ws), patch.object(rl, "pool", pool):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_create_db_role")(
                rl.CreateDBRoleInput(identity_name=SP_ID, identity_type="SERVICE_PRINCIPAL",
                                     method="sql")
            ))
        sqls = [c.args for c in pool.execute_query.call_args_list]
        assert sqls == [
            ("CREATE EXTENSION IF NOT EXISTS databricks_auth",),
            ("SELECT databricks_create_role(%s, %s)", (SP_ID, "SERVICE_PRINCIPAL")),
        ]
        ws.postgres.create_role.assert_not_called()
        assert out["method"] == "sql"

    async def test_governance_blocks_create(self, ws):
        with patch.object(la, "client", return_value=ws):
            out = await _tools(rl.register_role_tools, _deny())("lakebase_create_db_role")(
                rl.CreateDBRoleInput(project_name="p1", identity_name=SP_ID,
                                     identity_type="SERVICE_PRINCIPAL")
            )
        assert out == "Error: denied by test policy"
        ws.postgres.create_role.assert_not_called()


class TestListDbRoles:
    def _roles(self):
        def role(role_id, pg, identity=None, auth=RoleAuthMethod.LAKEBASE_OAUTH_V1):
            return Role(
                name=f"{BRANCH}/roles/{role_id}",
                status=RoleRoleStatus(postgres_role=pg, identity_type=identity,
                                      auth_method=auth, role_id=role_id),
            )

        return [
            role("rol-auth", "authenticator", auth=RoleAuthMethod.PG_PASSWORD_SCRAM_SHA_256),
            role("rol-anon", "anonymous", auth=RoleAuthMethod.NO_LOGIN),
            role("sp-mcp", SP_ID, RoleIdentityType.SERVICE_PRINCIPAL),
            role("rol-user", "alice@example.com", RoleIdentityType.USER),
        ]

    async def test_lists_via_api_and_hides_system_roles(self, ws):
        ws.postgres.list_roles.return_value = iter(self._roles())
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_list_db_roles")(
                rl.ListDBRolesInput(project_name="p1")
            ))
        ws.postgres.list_roles.assert_called_once_with(parent=BRANCH)
        _no_legacy_calls(ws)
        assert out["branch"] == BRANCH
        assert [r["postgres_role"] for r in out["roles"]] == [SP_ID, "alice@example.com"]
        sp = out["roles"][0]
        assert sp["role_id"] == "sp-mcp"
        assert sp["identity_type"] == "SERVICE_PRINCIPAL" and sp["auth_method"] == "LAKEBASE_OAUTH_V1"

    async def test_include_system(self, ws):
        ws.postgres.list_roles.return_value = iter(self._roles())
        with patch.object(la, "client", return_value=ws):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_list_db_roles")(
                rl.ListDBRolesInput(project_name="p1", include_system=True)
            ))
        assert out["role_count"] == 4


class TestSetupDataApiAccess:
    async def test_grants_are_quoted_sql(self):
        pool = MagicMock(execute_query=AsyncMock(return_value=[]))
        with patch.object(rl, "pool", pool):
            out = json.loads(await _tools(rl.register_role_tools)("lakebase_setup_data_api_access")(
                rl.SetupDataAPIAccessInput(identity_name=SP_ID, schema_name="api",
                                           privileges=["SELECT", "INSERT", "SELECT"],
                                           grant_functions=True)
            ))
        sqls = [c.args[0] for c in pool.execute_query.call_args_list]
        assert sqls == [
            f'GRANT "{SP_ID}" TO authenticator',
            f'GRANT USAGE ON SCHEMA "api" TO "{SP_ID}"',
            f'GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA "api" TO "{SP_ID}"',
            f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA "api" TO "{SP_ID}"',
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "api" TO "{SP_ID}"',
        ]
        assert out["grants_executed"] == sqls

    async def test_identifier_injection_is_quoted(self):
        pool = MagicMock(execute_query=AsyncMock(return_value=[]))
        with patch.object(rl, "pool", pool):
            await _tools(rl.register_role_tools)("lakebase_setup_data_api_access")(
                rl.SetupDataAPIAccessInput(identity_name='x" TO authenticator; DROP TABLE t; --',
                                           grant_sequences=False)
            )
        first = pool.execute_query.call_args_list[0].args[0]
        assert first == 'GRANT "x"" TO authenticator; DROP TABLE t; --" TO authenticator'

    def test_unknown_privilege_rejected(self):
        with pytest.raises(ValidationError):
            rl.SetupDataAPIAccessInput(identity_name=SP_ID, privileges=["ALL; DROP TABLE t"])

    async def test_grant_role_permission_message(self):
        pool = MagicMock(execute_query=AsyncMock(
            side_effect=Exception('permission denied to grant role "x"')
        ))
        with patch.object(rl, "pool", pool):
            out = await _tools(rl.register_role_tools)("lakebase_setup_data_api_access")(
                rl.SetupDataAPIAccessInput(identity_name="x")
            )
        assert "method='sql'" in out
