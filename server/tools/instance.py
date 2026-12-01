"""Lakebase project lifecycle tools.

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``).
Hierarchy: Workspace -> Project(s) -> Branch(es) -> Endpoint(s) + Database(s).

Lakebase Postgres logins use short-lived OAuth tokens minted on demand with
``generate_database_credential``; there is no API to list or rotate them.
"""
import asyncio
import json
import os
from datetime import timedelta
from typing import Dict, Literal, Optional
from urllib.parse import quote

from google.protobuf.duration_pb2 import Duration
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, model_validator
from databricks.sdk.service.postgres import (
    EndpointType,
    InitialBranchSpec,
    Project,
    ProjectCustomTag,
    ProjectDefaultEndpointSettings,
    ProjectSpec,
)

from server import lakebase_api as la
from server.governance.policy import GovernancePolicy
from server.tools.branching import BRANCH_ID_PATTERN, _branch_summary
from server.utils.errors import handle_error

# create_project: 3-63 chars, starts with a lowercase letter, ends with a
# lowercase letter or digit, only lowercase letters, digits and hyphens.
PROJECT_ID_PATTERN = r"^[a-z][a-z0-9-]{1,61}[a-z0-9]$"
POSTGRES_PORT = 5432
DEFAULT_DATABASE = "databricks_postgres"
REDACTED = "****"


class ListProjectsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name_contains: Optional[str] = Field(
        default=None,
        description="Only return projects whose id or display name contains this text (case-insensitive)",
    )
    show_deleted: bool = Field(
        default=False, description="Include soft-deleted projects (restorable for 7 days)"
    )


class DescribeProjectInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")


class GetConnectionStringInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id. Omit (or 'production'/'main') for the project's default branch.",
    )
    compute_type: Literal["primary", "replica"] = Field(
        default="primary",
        description="'primary' (read-write endpoint) or 'replica' (read-only endpoint)",
    )
    endpoint_name: Optional[str] = Field(
        default=None,
        description="Endpoint id to connect to. Overrides compute_type when set.",
    )
    database: str = Field(
        default=DEFAULT_DATABASE, description="Postgres database name"
    )
    show_password: bool = Field(
        default=False,
        description=(
            "Mint a short-lived OAuth token (valid up to 1 hour) and return it as the "
            "password. By default the password is redacted and no token is minted."
        ),
    )
    redact: bool = Field(
        default=True,
        description="Deprecated: redact=false is the same as show_password=true.",
    )


class CreateProjectInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(
        ...,
        description=(
            "Id for the new project (becomes projects/{id}): 3-63 lowercase letters, digits "
            "and hyphens, starting with a letter and ending with a letter or digit"
        ),
        pattern=PROJECT_ID_PATTERN,
    )
    display_name: Optional[str] = Field(
        default=None, description="Human-readable project name", min_length=1, max_length=256
    )
    pg_version: Optional[int] = Field(
        default=None, description="Major Postgres version (API default: 17)", ge=1
    )
    history_retention_days: Optional[int] = Field(
        default=None,
        description=(
            "Point-in-time restore window shared by all branches. The API documents "
            "2-35 days (default 7)."
        ),
        ge=1,
        le=35,
    )
    min_cu: Optional[float] = Field(
        default=None,
        description="Default minimum Compute Units for the project's endpoints (>= 0.5)",
        ge=0.5,
    )
    max_cu: Optional[float] = Field(
        default=None,
        description="Default maximum Compute Units for the project's endpoints (>= 0.5)",
        ge=0.5,
    )
    suspend_timeout_seconds: Optional[int] = Field(
        default=None,
        description="Scale to zero after this many idle seconds (60-604800)",
        ge=60,
        le=604800,
    )
    no_suspension: Optional[bool] = Field(
        default=None,
        description="Never scale to zero. Cannot be combined with suspend_timeout_seconds.",
    )
    default_branch: Optional[str] = Field(
        default=None,
        description="Id for the initial default branch (API default: 'production')",
        pattern=BRANCH_ID_PATTERN,
    )
    protect_default_branch: Optional[bool] = Field(
        default=None, description="Protect the initial default branch from deletion"
    )
    custom_tags: Optional[Dict[str, str]] = Field(
        default=None, description="Custom tags for billing and cost tracking"
    )
    wait_seconds: int = Field(
        default=120,
        description="Seconds to wait for the project to be ready (0 = return the operation at once)",
        ge=0,
        le=600,
    )

    @model_validator(mode="after")
    def _check_compute(self):
        if self.no_suspension and self.suspend_timeout_seconds is not None:
            raise ValueError("no_suspension and suspend_timeout_seconds are mutually exclusive")
        if self.min_cu is not None and self.max_cu is not None and self.min_cu > self.max_cu:
            raise ValueError("min_cu must not exceed max_cu")
        return self


class DeleteProjectInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name to delete")
    confirm: bool = Field(
        default=False,
        description="Safety confirmation. Must be set to True to proceed with deletion.",
    )
    purge: bool = Field(
        default=False,
        description=(
            "Delete permanently right away. By default the project is soft-deleted and "
            "can be restored for 7 days."
        ),
    )


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _project_summary(p, detail: bool = False) -> dict:
    d = p.as_dict()
    st = d.get("status", {})
    summary = {
        "project_id": d.get("project_id") or st.get("project_id") or d["name"].split("/", 1)[-1],
        "name": d.get("name"),
        "display_name": st.get("display_name"),
        "owner": st.get("owner"),
        "pg_version": st.get("pg_version"),
        "default_branch": st.get("default_branch"),
        "created": d.get("create_time"),
        "compute_last_active": st.get("compute_last_active_time"),
        "deleted": d.get("delete_time"),
        "purge_time": d.get("purge_time"),
    }
    if detail:
        summary.update(
            {
                "uid": d.get("uid"),
                "updated": d.get("update_time"),
                "history_retention": st.get("history_retention_duration"),
                "default_endpoint_settings": st.get("default_endpoint_settings"),
                "storage_bytes": st.get("synthetic_storage_size_bytes"),
                "branch_logical_size_limit_bytes": st.get("branch_logical_size_limit_bytes"),
                "enable_pg_native_login": st.get("enable_pg_native_login"),
                "budget_policy_id": st.get("budget_policy_id"),
                "custom_tags": st.get("custom_tags"),
            }
        )
    return _drop_none(summary)


def _endpoint_type(ep) -> Optional[EndpointType]:
    return (ep.status and ep.status.endpoint_type) or (ep.spec and ep.spec.endpoint_type)


def _endpoint_summary(ep) -> dict:
    d = ep.as_dict()
    st = d.get("status", {})
    hosts = st.get("hosts", {})
    ep_type = st.get("endpoint_type") or d.get("spec", {}).get("endpoint_type") or ""
    return _drop_none(
        {
            "endpoint": d.get("endpoint_id") or d["name"].rsplit("/", 1)[-1],
            "name": d["name"],
            "type": ep_type.replace("ENDPOINT_TYPE_", "").lower() or None,
            "state": st.get("current_state"),
            "pending_state": st.get("pending_state"),
            "min_cu": st.get("autoscaling_limit_min_cu"),
            "max_cu": st.get("autoscaling_limit_max_cu"),
            "suspend_timeout": st.get("suspend_timeout_duration"),
            "disabled": st.get("disabled"),
            "host": hosts.get("host"),
            "pooled_host": hosts.get("read_write_pooled_host") or hosts.get("read_only_pooled_host"),
            "last_active": st.get("last_active_time"),
        }
    )


def _operation_result(op, wait_seconds: int) -> dict:
    """la.operation_result, with the operation name resolved.

    The SDK's *Operation wrappers expose ``name`` as a method, not a property.
    """
    try:
        result = la.operation_result(op, wait_seconds)
    except TimeoutError:
        result = {
            "done": False,
            "operation": op.name,
            "note": f"Still running after {wait_seconds}s.",
        }
    if callable(result.get("operation")):
        result["operation"] = result["operation"]()
    return result


def _duration(seconds: int) -> Duration:
    d = Duration()
    d.FromTimedelta(timedelta(seconds=seconds))
    return d


def _list_projects(ws, show_deleted: bool) -> list:
    return list(ws.postgres.list_projects(show_deleted=show_deleted or None))


def _list_endpoints(ws, branch: str) -> list:
    return list(ws.postgres.list_endpoints(parent=branch))


def _connection_endpoint(ws, project: str, branch: Optional[str], endpoint: Optional[str],
                         compute_type: str):
    """Pick the endpoint to connect to: (endpoint, host, pooled_host, read_only)."""
    if endpoint:
        if endpoint.startswith("projects/"):
            name = endpoint
        else:
            name = f"{la.branch_name(ws, project, branch)}/endpoints/{endpoint}"
        ep = ws.postgres.get_endpoint(name=name)
        return _hosts(ep, read_only=_endpoint_type(ep) == EndpointType.ENDPOINT_TYPE_READ_ONLY)

    br = la.branch_name(ws, project, branch)
    endpoints = _list_endpoints(ws, br)
    read_only = compute_type == "replica"
    want = EndpointType.ENDPOINT_TYPE_READ_ONLY if read_only else EndpointType.ENDPOINT_TYPE_READ_WRITE
    for ep in endpoints:
        if _endpoint_type(ep) == want:
            return _hosts(ep, read_only=read_only)
    if read_only:
        # A read-write endpoint with readable secondaries also serves read-only traffic.
        for ep in endpoints:
            hosts = ep.status and ep.status.hosts
            if hosts and hosts.read_only_host:
                return _hosts(ep, read_only=True)
        raise ValueError(
            f"{br} has no read-only endpoint. Create one with lakebase_create_read_replica "
            "or use compute_type='primary'."
        )
    raise ValueError(
        f"{br} has no read-write endpoint. Create one with lakebase_create_endpoint."
    )


def _hosts(ep, read_only: bool) -> tuple:
    hosts = ep.status and ep.status.hosts
    if not hosts or not hosts.host:
        state = ep.status and ep.status.current_state
        raise ValueError(
            f"{ep.name} has no host yet (state: {state.value if state else 'unknown'}). Retry shortly."
        )
    if read_only:
        return ep, hosts.read_only_host or hosts.host, hosts.read_only_pooled_host, True
    return ep, hosts.host, hosts.read_write_pooled_host, False


def _postgres_user(ws) -> str:
    """The caller's Postgres role: the app service principal on Apps, else the SDK identity."""
    return os.environ.get("DATABRICKS_CLIENT_ID") or ws.current_user.me().user_name


def _uri(user: str, password: str, host: Optional[str], database: str) -> Optional[str]:
    if not host:
        return None
    secret = password if password == REDACTED else quote(password, safe="")
    return (
        f"postgresql://{quote(user, safe='')}:{secret}"
        f"@{host}:{POSTGRES_PORT}/{quote(database, safe='')}?sslmode=require"
    )


def register_instance_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_list_projects",
        annotations={
            "title": "List Lakebase Projects",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_list_projects(params: ListProjectsInput) -> str:
        """List the Lakebase projects the current identity can access: id, display name,
        owner, Postgres version, default branch, creation and last-activity time.

        Lakebase Autoscaling hierarchy: Project -> Branch(es) -> Endpoint(s)."""
        try:
            ws = la.client()
            projects = await la.run(_list_projects, ws, params.show_deleted)
            summaries = [_project_summary(p) for p in projects]
            if params.name_contains:
                needle = params.name_contains.lower()
                summaries = [
                    s for s in summaries
                    if needle in s["project_id"].lower()
                    or needle in (s.get("display_name") or "").lower()
                ]
            return json.dumps(
                {"count": len(summaries), "projects": summaries}, indent=2, default=str
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_describe_project",
        annotations={
            "title": "Describe Lakebase Project",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_describe_project(params: DescribeProjectInput) -> str:
        """Describe a Lakebase project: configuration (Postgres version, history retention,
        default compute settings, storage), its branches, and each branch's endpoints
        (type, state, CU range, scale-to-zero timeout, hosts)."""
        try:
            ws = la.client()
            name = await la.run(la.project_name, ws, params.project_name)
            project, branches = await asyncio.gather(
                la.run(ws.postgres.get_project, name=name),
                la.run(lambda: list(ws.postgres.list_branches(parent=name))),
            )
            endpoint_lists = await asyncio.gather(
                *(la.run(_list_endpoints, ws, b.name) for b in branches),
                return_exceptions=True,
            )
            branch_rows = []
            for b, eps in zip(branches, endpoint_lists):
                row = _branch_summary(b)
                if isinstance(eps, Exception):
                    row["endpoints_error"] = str(eps)
                else:
                    row["endpoints"] = [_endpoint_summary(ep) for ep in eps]
                branch_rows.append(row)
            return json.dumps(
                {"project": _project_summary(project, detail=True), "branches": branch_rows},
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_get_connection_string",
        annotations={
            "title": "Get Lakebase Connection String",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_get_connection_string(
        params: GetConnectionStringInput,
    ) -> str:
        """Get the PostgreSQL connection details for a Lakebase branch endpoint.

        Returns the direct and pooled hosts, port, database, user and a connection URI.
        - compute_type='primary': the branch's read-write endpoint (default)
        - compute_type='replica': a read-only endpoint

        The user is the caller's identity (the app service principal on Databricks
        Apps). The password is a short-lived OAuth token: it is redacted by default and
        only minted with show_password=true. Tokens are checked at login only, so open
        connections outlive them."""
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            ep, host, pooled_host, read_only = await la.run(
                _connection_endpoint, ws, project, params.branch_name,
                params.endpoint_name, params.compute_type,
            )
            user = await la.run(_postgres_user, ws)
            reveal = params.show_password or not params.redact

            password = REDACTED
            expires = None
            if reveal:
                cred = await la.run(ws.postgres.generate_database_credential, endpoint=ep.name)
                password = cred.token
                expires = cred.expire_time.ToJsonString() if cred.expire_time else None

            ep_type = _endpoint_type(ep)
            state = ep.status and ep.status.current_state
            result = {
                "connection_string": _uri(user, password, host, params.database),
                "pooled_connection_string": _uri(user, password, pooled_host, params.database),
                "host": host,
                "pooled_host": pooled_host,
                "port": POSTGRES_PORT,
                "database": params.database,
                "user": user,
                "password": password,
                "sslmode": "require",
                "project": project,
                "branch": ep.name.rsplit("/endpoints/", 1)[0],
                "endpoint": ep.name,
                "endpoint_type": ep_type.value if ep_type else None,
                "endpoint_state": state.value if state else None,
                "compute_type": "replica" if read_only else "primary",
            }
            if reveal:
                result["password_expires"] = expires
                result["warning"] = (
                    "The OAuth token is returned in PLAINTEXT. Do not log or share this output."
                )
                result["note"] = (
                    "The password is a short-lived OAuth token for your identity. It is "
                    "checked only at login; call again for a fresh one."
                )
            else:
                result["note"] = (
                    "Password redacted; no token was minted. Call again with "
                    "show_password=true to mint a short-lived OAuth token for this user."
                )
            return json.dumps(_drop_none(result), indent=2, default=str)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_create_project",
        annotations={
            "title": "Create Lakebase Project",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_project(params: CreateProjectInput) -> str:
        """Create a new Lakebase Autoscaling project.

        The project starts with one default branch ('production' unless default_branch
        is set), a read-write endpoint on it, a Postgres database named
        databricks_postgres, and a Postgres role for the calling identity. Compute
        settings given here become the project's defaults for new endpoints."""
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_project")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            spec = ProjectSpec(display_name=params.display_name, pg_version=params.pg_version)
            if params.history_retention_days:
                spec.history_retention_duration = _duration(params.history_retention_days * 86400)
            if params.default_branch:
                spec.default_branch = (
                    f"projects/{params.project_name}/branches/{params.default_branch}"
                )
            if params.custom_tags:
                spec.custom_tags = [
                    ProjectCustomTag(key=k, value=v) for k, v in params.custom_tags.items()
                ]
            settings = ProjectDefaultEndpointSettings(
                autoscaling_limit_min_cu=params.min_cu,
                autoscaling_limit_max_cu=params.max_cu,
                no_suspension=params.no_suspension or None,
            )
            if params.suspend_timeout_seconds is not None:
                settings.suspend_timeout_duration = _duration(params.suspend_timeout_seconds)
            if settings.as_dict():
                spec.default_endpoint_settings = settings
            project = Project(spec=spec)
            if params.protect_default_branch is not None:
                project.initial_branch_spec = InitialBranchSpec(
                    is_protected=params.protect_default_branch
                )

            ws = la.client()
            op = await la.run(
                ws.postgres.create_project, project=project, project_id=params.project_name
            )
            result = await la.run(_operation_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "project": f"projects/{params.project_name}",
                    **result,
                    "message": (
                        f"Project '{params.project_name}' "
                        + ("is ready" if result["done"] else "is being created")
                        + ". Use lakebase_describe_project to see its branch and endpoint, "
                        "and lakebase_get_connection_string to connect."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_delete_project",
        annotations={
            "title": "Delete Lakebase Project",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_delete_project(params: DeleteProjectInput) -> str:
        """Delete a Lakebase project.

        THIS IS A DESTRUCTIVE OPERATION. The project stops accepting connections and all
        branches, endpoints and data go with it. By default it is soft-deleted and can be
        restored for 7 days; purge=true deletes it permanently right away.

        Requires confirm=True as a safety check. Without it, the request is rejected."""
        if not params.confirm:
            return json.dumps(
                {
                    "error": "Safety check failed. Set confirm=True to proceed with deletion.",
                    "project_name": params.project_name,
                    "hint": "This deletes the project with all its branches, endpoints and data.",
                },
                indent=2,
            )
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_delete_project")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            name = await la.run(la.project_name, ws, params.project_name)
            op = await la.run(ws.postgres.delete_project, name=name, purge=params.purge or None)
            result = await la.run(_operation_result, op, 0)
            return json.dumps(
                {
                    "status": "deleting",
                    "project": name,
                    "purge": params.purge,
                    "operation": result["operation"],
                    "message": (
                        "Project is being permanently deleted."
                        if params.purge
                        else "Project is being soft-deleted; it can be restored for 7 days."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)
