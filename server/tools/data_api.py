"""Lakebase Data API tools — REST-based CRUD via the PostgREST interface.

The Data API provides a RESTful interface to Lakebase tables, authenticated
with Databricks OAuth tokens. It supports filtering (eq, gte, lte, neq,
like, in), sorting, pagination, column selection, and resource embedding.

The Data API configuration is a resource of a Postgres database
(``projects/{p}/branches/{b}/databases/{d}/data-api``) managed through the
Lakebase Autoscaling API (``WorkspaceClient.postgres``). Its status carries the
REST URL; requests are authenticated with a database credential minted for the
branch's read-write endpoint.

Ref: https://docs.databricks.com/aws/en/oltp/projects/data-api
"""

import json
from typing import Annotated, Any, Optional
from urllib.parse import urlsplit, urlunsplit

from databricks.sdk.common.types.fieldmask import FieldMask
from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import (
    DataApi,
    DataApiDataApiSpec,
    EndpointType,
    OpenApiMode,
)
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from server import lakebase_api as la
from server.config import config
from server.data_api_client import DataAPIError, LakebaseDataAPIClient
from server.governance.policy import GovernancePolicy
from server.utils.errors import handle_error

DEFAULT_DATABASE = "databricks_postgres"
# Data API db_schemas entries: 1-63 chars, [a-zA-Z_][a-zA-Z0-9_$]*
PgSchemaName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z_][a-zA-Z0-9_$]{0,62}$")]


class _DataAPITarget(BaseModel):
    """Which database's Data API a call goes to."""

    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id. Defaults to the project's default branch.",
    )
    database_name: Optional[str] = Field(
        default=None,
        description=(
            "Postgres database whose Data API to use "
            "(default: LAKEBASE_DATABASE, else databricks_postgres)"
        ),
    )


class DataAPIGetInput(_DataAPITarget):
    table: str = Field(
        ...,
        description="Table name to query (e.g., 'clients', 'projects')",
    )
    schema_name: str = Field(
        default="public",
        description="Schema name (default: public). Must be in the Data API's exposed schemas.",
    )
    filters: Optional[dict[str, str]] = Field(
        default=None,
        description=(
            "PostgREST filter expressions as key-value pairs. "
            "Keys are column names, values use operator syntax: "
            "eq.value, gte.5, lte.100, neq.draft, like.*foo*, in.(a,b,c). "
            "Example: {'status': 'eq.active', 'priority': 'gte.3'}"
        ),
    )
    select: Optional[str] = Field(
        default=None,
        description=(
            "Columns to return, comma-separated. Supports resource embedding: "
            "'id,name,projects(id,name)' embeds related projects."
        ),
    )
    order: Optional[str] = Field(
        default=None,
        description="Sort order: 'column.asc' or 'column.desc' (e.g., 'created_at.desc')",
    )
    limit: Optional[int] = Field(
        default=None, description="Maximum rows to return", ge=1, le=10000
    )
    offset: Optional[int] = Field(
        default=None, description="Number of rows to skip (for pagination)", ge=0
    )
    use_replica: bool = Field(
        default=False,
        description=(
            "Send the read to the branch's read-only endpoint (read replica), if it has one. "
            "Falls back to the read-write endpoint otherwise."
        ),
    )


class DataAPIInsertInput(_DataAPITarget):
    table: str = Field(..., description="Table name to insert into")
    schema_name: str = Field(default="public", description="Schema name")
    rows: list[dict[str, Any]] = Field(
        ...,
        description="Rows to insert as a list of dicts. Example: [{'name': 'Alice', 'email': 'alice@co.com'}]",
        min_length=1,
        max_length=1000,
    )


class DataAPIUpdateInput(_DataAPITarget):
    table: str = Field(..., description="Table name to update")
    schema_name: str = Field(default="public", description="Schema name")
    filters: dict[str, str] = Field(
        ...,
        description=(
            "Filter to select rows to update. REQUIRED to prevent accidental full-table updates. "
            "Example: {'id': 'eq.5'}"
        ),
        min_length=1,
    )
    data: dict[str, Any] = Field(
        ...,
        description="Column values to set. Example: {'status': 'completed'}",
        min_length=1,
    )


class DataAPIDeleteInput(_DataAPITarget):
    table: str = Field(..., description="Table name to delete from")
    schema_name: str = Field(default="public", description="Schema name")
    filters: dict[str, str] = Field(
        ...,
        description=(
            "Filter to select rows to delete. REQUIRED to prevent accidental full-table deletes. "
            "Example: {'id': 'eq.5'}"
        ),
        min_length=1,
    )


class DataAPISchemaInput(_DataAPITarget):
    pass


class DataAPIConfigureInput(_DataAPITarget):
    exposed_schemas: Optional[list[PgSchemaName]] = Field(
        default=None,
        description="Schemas to expose via the Data API (Lakebase default: ['public'])",
        min_length=1,
        max_length=100,
    )
    max_rows: Optional[int] = Field(
        default=None,
        description="Maximum rows per response. 0 removes the limit.",
        ge=0,
    )
    cors_allowed_origins: Optional[list[str]] = Field(
        default=None,
        description=(
            "Allowed CORS origins, e.g. ['https://myapp.com']. ['*'] or an empty list "
            "allows all origins; list production origins for security."
        ),
    )
    openapi_enabled: Optional[bool] = Field(
        default=None,
        description=(
            "Serve /openapi.json for client generation. When enabled it describes every "
            "exposed object, regardless of the caller's privileges."
        ),
    )
    server_timing_enabled: Optional[bool] = Field(
        default=None,
        description="Add Server-Timing headers to responses for performance debugging",
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the change to apply (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class DataAPIStatusInput(_DataAPITarget):
    pass


def _default_database() -> str:
    return config.lakebase_database or DEFAULT_DATABASE


def _data_api_resource(database: str) -> str:
    return f"{database}/data-api"


def _resolve_database(ws, params: _DataAPITarget) -> tuple[str, str]:
    """(branch resource name, database resource name) for the request."""
    branch = la.branch_name(ws, params.project_name, params.branch_name)
    database = la.database_name(
        ws, params.project_name, branch, params.database_name or _default_database()
    )
    return branch, database


def _replica_url(ws, branch: str, url: str) -> str:
    """The Data API URL on the branch's read-only endpoint, or "" if it has none.

    Read replicas serve the same path on their own host (the read-write
    endpoint's ``-ro`` host does not serve the Data API).
    """
    for ep in ws.postgres.list_endpoints(parent=branch):
        ep_type = (ep.status and ep.status.endpoint_type) or (ep.spec and ep.spec.endpoint_type)
        host = ep.status and ep.status.hosts and ep.status.hosts.host
        if ep_type == EndpointType.ENDPOINT_TYPE_READ_ONLY and host:
            return urlunsplit(urlsplit(url)._replace(netloc=host))
    return ""


async def _get_data_api_client(
    params: _DataAPITarget, use_replica: bool = False
) -> LakebaseDataAPIClient:
    """Data API client for the target database, with a freshly minted OAuth token.

    The base URL is the Data API's ``status.url``; the Bearer token is a database
    credential for the branch's read-write endpoint.
    """
    ws = la.client()
    branch, database = await la.run(_resolve_database, ws, params)
    try:
        data_api = await la.run(ws.postgres.get_data_api, name=_data_api_resource(database))
    except NotFound:
        data_api = None
    url = data_api.status.url if data_api and data_api.status else None
    if not url:
        raise ValueError(
            f"The Data API is not enabled on {database}. "
            "Enable it with lakebase_data_api_configure."
        )
    endpoint = await la.run(la.endpoint_name, ws, params.project_name, branch)
    credential = await la.run(ws.postgres.generate_database_credential, endpoint=endpoint)
    if not credential.token:
        raise ValueError(f"No database credential was returned for {endpoint}.")
    replica = await la.run(_replica_url, ws, branch, url) if use_replica else ""
    return LakebaseDataAPIClient(url, credential.token, replica)


def _op_name(op) -> Optional[str]:
    """SDK operation wrappers expose ``name()`` as a method."""
    name = getattr(op, "name", None)
    return name() if callable(name) else name


def _operation_result(op, wait_seconds: int) -> dict:
    try:
        result = la.operation_result(op, wait_seconds)
    except TimeoutError:
        result = {"done": False}
    result["operation"] = _op_name(op)
    return result


def _requested_spec(params: DataAPIConfigureInput) -> dict[str, Any]:
    """DataApiDataApiSpec field -> requested value (None clears the field)."""
    fields: dict[str, Any] = {}
    if params.exposed_schemas is not None:
        fields["db_schemas"] = params.exposed_schemas
    if params.max_rows is not None:
        fields["db_max_rows"] = params.max_rows or None  # 0 = no limit
    if params.cors_allowed_origins is not None:
        fields["server_cors_allowed_origins"] = params.cors_allowed_origins
    if params.openapi_enabled is not None:
        fields["openapi_mode"] = (
            OpenApiMode.OPEN_API_MODE_IGNORE_PRIVILEGES
            if params.openapi_enabled
            else OpenApiMode.OPEN_API_MODE_DISABLED
        )
    if params.server_timing_enabled is not None:
        fields["server_timing_enabled"] = params.server_timing_enabled
    return fields


def _same(field: str, current: Any, wanted: Any) -> bool:
    if field == "server_cors_allowed_origins":
        return sorted(current or []) == sorted(wanted or [])
    if field == "server_timing_enabled":
        return bool(current) == bool(wanted)
    if field == "openapi_mode":
        return (current or OpenApiMode.OPEN_API_MODE_DISABLED) == wanted
    return current == wanted


def _describe(value: Any) -> Any:
    return value.value if isinstance(value, OpenApiMode) else value


def _data_api_summary(data_api: DataApi) -> dict:
    d = data_api.as_dict()
    status = d.get("status", {})
    return {
        "enabled": True,
        "name": d.get("name"),
        "database": d.get("parent"),
        "url": status.get("url"),
        "exposed_schemas": status.get("db_schemas"),
        "available_schemas": status.get("available_schemas"),
        "max_rows": status.get("db_max_rows"),
        "cors_allowed_origins": status.get("server_cors_allowed_origins", []),
        "openapi_mode": status.get("openapi_mode"),
        "server_timing_enabled": bool(status.get("server_timing_enabled")),
        "aggregates_enabled": status.get("db_aggregates_enabled"),
        "jwt_role_claim_key": status.get("jwt_role_claim_key"),
        "created": d.get("create_time"),
        "updated": d.get("update_time"),
    }


def register_data_api_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_data_api_get",
        annotations={
            "title": "Data API — Query Rows",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_get(params: DataAPIGetInput) -> str:
        """Query rows from a Lakebase table via the REST Data API.

        Uses the PostgREST-based Data API for HTTP-native access without
        a PostgreSQL wire connection. Supports:
        - Filtering: eq, gte, lte, neq, like, in operators
        - Column selection and resource embedding (joins)
        - Sorting and pagination (limit/offset)
        - Read replica routing for lower latency

        Authentication uses Databricks OAuth tokens. The requesting identity
        must have a Postgres role granted to the authenticator role.

        Example filters:
          {'status': 'eq.active', 'created_at': 'gte.2024-01-01'}
          {'name': 'like.*Smith*'}
          {'category': 'in.(electronics,clothing)'}
        """
        try:
            client = await _get_data_api_client(params, use_replica=params.use_replica)
            try:
                result = await client.get(
                    params.schema_name,
                    params.table,
                    filters=params.filters,
                    select=params.select,
                    order=params.order,
                    limit=params.limit,
                    offset=params.offset,
                    use_replica=params.use_replica,
                )
                rows = result if isinstance(result, list) else [result]
                return json.dumps(
                    {
                        "row_count": len(rows),
                        "rows": rows,
                        "routed_to": (
                            "replica" if params.use_replica and client.has_replica else "primary"
                        ),
                    },
                    indent=2,
                    default=str,
                )
            finally:
                await client.close()
        except DataAPIError as e:
            return _format_data_api_error(e)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_insert",
        annotations={
            "title": "Data API — Insert Rows",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_insert(params: DataAPIInsertInput) -> str:
        """Insert rows into a Lakebase table via the REST Data API.

        Sends a POST request to the PostgREST endpoint. Supports single or
        bulk inserts (up to 1000 rows per call).

        The requesting identity must have INSERT privileges granted on the
        target table, and the role must be granted to authenticator.

        Returns the inserted rows with server-generated values (IDs, defaults).
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_data_api_insert")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            client = await _get_data_api_client(params)
            try:
                result = await client.insert(
                    params.schema_name, params.table, params.rows
                )
                return json.dumps(
                    {
                        "status": "inserted",
                        "rows_inserted": len(params.rows),
                        "result": result,
                    },
                    indent=2,
                    default=str,
                )
            finally:
                await client.close()
        except DataAPIError as e:
            return _format_data_api_error(e)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_update",
        annotations={
            "title": "Data API — Update Rows",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_update(params: DataAPIUpdateInput) -> str:
        """Update rows in a Lakebase table via the REST Data API.

        Sends a PATCH request to the PostgREST endpoint. Filters are REQUIRED
        to prevent accidental full-table updates.

        The requesting identity must have UPDATE privileges on the target table.

        Returns the updated rows.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_data_api_update")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            client = await _get_data_api_client(params)
            try:
                result = await client.update(
                    params.schema_name,
                    params.table,
                    params.filters,
                    params.data,
                )
                return json.dumps(
                    {"status": "updated", "result": result},
                    indent=2,
                    default=str,
                )
            finally:
                await client.close()
        except DataAPIError as e:
            return _format_data_api_error(e)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_delete",
        annotations={
            "title": "Data API — Delete Rows",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_delete(params: DataAPIDeleteInput) -> str:
        """Delete rows from a Lakebase table via the REST Data API.

        Sends a DELETE request to the PostgREST endpoint. Filters are REQUIRED
        to prevent accidental full-table deletes.

        The requesting identity must have DELETE privileges on the target table.
        Returns the deleted rows.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_data_api_delete")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            client = await _get_data_api_client(params)
            try:
                result = await client.delete(
                    params.schema_name, params.table, params.filters
                )
                return json.dumps(
                    {"status": "deleted", "result": result},
                    indent=2,
                    default=str,
                )
            finally:
                await client.close()
        except DataAPIError as e:
            return _format_data_api_error(e)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_schema",
        annotations={
            "title": "Data API — OpenAPI Schema",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_schema(params: DataAPISchemaInput) -> str:
        """Fetch the OpenAPI 3 schema from the Data API.

        Requires OpenAPI to be enabled (lakebase_data_api_configure with
        openapi_enabled=True). The schema describes all exposed tables, their
        columns, and available operations. Can be used to generate typed clients
        (TypeScript, Python, Go) or imported into Postman/Swagger UI.
        """
        try:
            client = await _get_data_api_client(params)
            try:
                result = await client.get_openapi_schema()
                return json.dumps(result, indent=2, default=str)
            finally:
                await client.close()
        except DataAPIError as e:
            if e.status_code == 404:
                return (
                    f"Error: OpenAPI schema not found — {e.detail}. "
                    "Check that OpenAPI is enabled (lakebase_data_api_status shows openapi_mode); "
                    "enable it with lakebase_data_api_configure(openapi_enabled=True)."
                )
            return _format_data_api_error(e)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_configure",
        annotations={
            "title": "Data API — Configure Settings",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_configure(
        params: DataAPIConfigureInput,
    ) -> str:
        """Enable the Lakebase Data API on a database, or change its settings.

        If the database has no Data API yet, this enables it with the given
        settings (Lakebase defaults for the rest). Otherwise only the settings
        that differ from the current configuration are updated.

        Settings:
        - exposed_schemas: Which schemas are accessible via REST (default: public)
        - max_rows: Hard cap on rows per response (0 removes the cap)
        - cors_allowed_origins: CORS allow-list (empty or ['*'] = all origins)
        - openapi_enabled: Serve /openapi.json for client generation
        - server_timing_enabled: Add Server-Timing headers for debugging
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_data_api_configure")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            _, database = await la.run(_resolve_database, ws, params)
            name = _data_api_resource(database)
            try:
                existing = await la.run(ws.postgres.get_data_api, name=name)
            except NotFound:
                existing = None
            requested = _requested_spec(params)

            if existing is None:
                spec = DataApiDataApiSpec(**{k: v for k, v in requested.items() if v is not None})
                op = await la.run(
                    ws.postgres.create_data_api,
                    parent=database,
                    data_api=DataApi(spec=spec),
                )
                result = await la.run(_operation_result, op, params.wait_seconds)
                return json.dumps(
                    {
                        "status": "enabled" if result["done"] else "enabling",
                        "data_api": name,
                        "settings": {k: _describe(v) for k, v in requested.items()},
                        **result,
                        "message": (
                            "Data API "
                            + ("enabled" if result["done"] else "is being enabled")
                            + f" on {database}. Use lakebase_data_api_status for its URL."
                        ),
                    },
                    indent=2,
                    default=str,
                )

            current = existing.status
            changes = {
                field: value
                for field, value in requested.items()
                if not _same(field, getattr(current, field, None), value)
            }
            if not changes:
                return json.dumps(
                    {
                        "status": "no_change",
                        "data_api": name,
                        "message": (
                            "No settings to change. Pass at least one setting that differs "
                            "from the current configuration (see lakebase_data_api_status)."
                        ),
                    },
                    indent=2,
                )
            update_mask = [f"spec.{field}" for field in changes]
            spec = DataApiDataApiSpec(**{k: v for k, v in changes.items() if v is not None})
            op = await la.run(
                ws.postgres.update_data_api,
                name=name,
                data_api=DataApi(name=name, spec=spec),
                update_mask=FieldMask(update_mask),
            )
            result = await la.run(_operation_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "configured" if result["done"] else "configuring",
                    "data_api": name,
                    "update_mask": update_mask,
                    "changes": {k: _describe(v) for k, v in changes.items()},
                    **result,
                    "message": (
                        "Data API settings "
                        + ("updated." if result["done"] else "are being updated.")
                        + " New tables or columns may need a Data API schema cache "
                        "refresh before they appear."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_data_api_status",
        annotations={
            "title": "Data API — Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_data_api_status(params: DataAPIStatusInput) -> str:
        """Check the Data API status for a Lakebase database.

        Returns whether the Data API is enabled, the REST endpoint URL, and the
        current configuration (exposed and available schemas, CORS, max rows,
        OpenAPI mode, Server-Timing).

        Use this before making Data API calls to verify the API is active
        and get the correct endpoint URL.
        """
        try:
            ws = la.client()
            _, database = await la.run(_resolve_database, ws, params)
            try:
                data_api = await la.run(
                    ws.postgres.get_data_api, name=_data_api_resource(database)
                )
            except NotFound:
                return json.dumps(
                    {
                        "enabled": False,
                        "database": database,
                        "message": (
                            "The Data API is not enabled on this database. "
                            "Enable it with lakebase_data_api_configure."
                        ),
                    },
                    indent=2,
                )
            return json.dumps(_data_api_summary(data_api), indent=2, default=str)
        except Exception as e:
            return handle_error(e)


def _format_data_api_error(e: DataAPIError) -> str:
    """Format Data API errors with actionable messages."""
    if e.status_code == 401:
        return (
            "Error: Data API authentication failed. The OAuth token may be expired "
            "or the requesting identity may not have a Postgres role. "
            "Use lakebase_create_db_role and lakebase_setup_data_api_access to configure it."
        )
    if e.status_code == 403:
        return (
            f"Error: Data API permission denied — {e.detail}. "
            "The identity's Postgres role may lack the required table privileges. "
            "Use lakebase_setup_data_api_access to grant permissions."
        )
    if e.status_code == 404:
        return (
            f"Error: Resource not found — {e.detail}. "
            "Check that the table exists and is in an exposed schema. "
            "Use lakebase_data_api_status to verify configuration."
        )
    if e.status_code == 405 and e.error_code == "25006":
        return (
            "Error: Write operation rejected — this endpoint is a read replica. "
            "Writes (INSERT, UPDATE, DELETE) must be sent to the primary endpoint. "
            "Set use_replica=false or use the primary endpoint URL."
        )
    return f"Error: Data API returned HTTP {e.status_code} — {e.detail}"
