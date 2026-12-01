"""Lakebase endpoint management tools — CRUD for branch compute endpoints.

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``). Endpoints
live under a branch: ``projects/{p}/branches/{b}/endpoints/{e}``. Each branch has
one read-write endpoint, created and deleted together with the branch, and can
have extra read-only endpoints (read replicas).

The helpers at the top are shared with ``server.tools.compute``.
"""
import json
from datetime import timedelta
from typing import Optional

from databricks.sdk.common import lro
from databricks.sdk.common.types.fieldmask import FieldMask
from databricks.sdk.service.postgres import Endpoint, EndpointSpec, EndpointType
from google.protobuf.duration_pb2 import Duration
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from server import lakebase_api as la
from server.governance.policy import GovernancePolicy
from server.utils.errors import handle_error

# Limits from the EndpointSpec docstrings in databricks-sdk (service/postgres.py).
CU_MIN = 0.5            # autoscaling_limit_min_cu: "Minimum value is 0.5"
CU_MAX = 64.0           # autoscaling_limit_max_cu: "The maximum value is 64"
CU_MAX_SPREAD = 16.0    # "(max - min) must not exceed 16"
SUSPEND_MIN_SECONDS = 60        # suspend_timeout_duration: "between 60s and 604800s"
SUSPEND_MAX_SECONDS = 604800
# create_endpoint endpoint_id: 3-63 chars, starts with a lowercase letter, ends with a
# lowercase letter or digit, only lowercase letters, digits and hyphens.
ENDPOINT_ID_PATTERN = r"^[a-z][a-z0-9-]{1,61}[a-z0-9]$"

MASK_MIN_CU = "spec.autoscaling_limit_min_cu"
MASK_MAX_CU = "spec.autoscaling_limit_max_cu"
MASK_SUSPEND_TIMEOUT = "spec.suspend_timeout_duration"
MASK_NO_SUSPENSION = "spec.no_suspension"
MASK_DISABLED = "spec.disabled"


# ---------------------------------------------------------------------------
# Shared helpers (also used by server.tools.compute)
# ---------------------------------------------------------------------------

def endpoint_type(ep) -> Optional[EndpointType]:
    """The endpoint's type; ``status`` is authoritative, ``spec`` may be omitted."""
    return (ep.status and ep.status.endpoint_type) or (ep.spec and ep.spec.endpoint_type)


def endpoint_summary(ep) -> dict:
    """Compact, JSON-ready view of an Endpoint (current values come from ``status``)."""
    d = ep.as_dict()
    st = d.get("status", {})
    spec = d.get("spec", {})
    hosts = st.get("hosts", {})
    ep_type = st.get("endpoint_type") or spec.get("endpoint_type") or ""
    timeout = st.get("suspend_timeout_duration") or spec.get("suspend_timeout_duration")
    min_cu = st.get("autoscaling_limit_min_cu", spec.get("autoscaling_limit_min_cu"))
    max_cu = st.get("autoscaling_limit_max_cu", spec.get("autoscaling_limit_max_cu"))
    name = d.get("name", "")
    return {
        "endpoint": name.rsplit("/", 1)[-1],
        "name": name,
        "branch": d.get("parent") or name.rsplit("/endpoints/", 1)[0],
        "type": ep_type.replace("ENDPOINT_TYPE_", "").lower() or None,
        "state": st.get("current_state"),
        "pending_state": st.get("pending_state"),
        "disabled": st.get("disabled", spec.get("disabled")),
        "min_cu": min_cu,
        "max_cu": max_cu,
        "autoscaling": (min_cu != max_cu) if min_cu is not None and max_cu is not None else None,
        # status omits suspend_timeout_duration when automatic suspension is disabled
        "scale_to_zero": bool(timeout),
        "suspend_timeout_seconds": _duration_seconds(timeout),
        "ha_group": st.get("group") or spec.get("group"),
        "host": hosts.get("host"),
        "pooled_host": hosts.get("read_write_pooled_host") or hosts.get("read_only_pooled_host"),
        "read_only_host": hosts.get("read_only_host"),
        "last_active": st.get("last_active_time"),
        "created": d.get("create_time"),
    }


def _duration_seconds(value) -> Optional[float]:
    """Protobuf Duration JSON ("7200s") -> seconds."""
    if not value:
        return None
    seconds = float(str(value).rstrip("s"))
    return int(seconds) if seconds.is_integer() else seconds


def cu_range_error(min_cu: Optional[float], max_cu: Optional[float]) -> Optional[str]:
    """Validate an autoscaling range against the API rules; returns an error or None."""
    for label, value in (("min_cu", min_cu), ("max_cu", max_cu)):
        if value is not None and not CU_MIN <= value <= CU_MAX:
            return f"Error: {label} ({value}) must be between {CU_MIN} and {CU_MAX:g} CU."
    if min_cu is None or max_cu is None:
        return None
    if min_cu > max_cu:
        return f"Error: min_cu ({min_cu}) must not exceed max_cu ({max_cu})."
    if max_cu - min_cu > CU_MAX_SPREAD:
        return (
            f"Error: Autoscaling range too wide. max_cu ({max_cu}) - min_cu ({min_cu}) = "
            f"{max_cu - min_cu:g}, but the maximum allowed spread is {CU_MAX_SPREAD:g} CU. "
            f"Try max_cu={min_cu + CU_MAX_SPREAD:g} or increase min_cu."
        )
    return None


def suspension_spec(timeout_seconds: int) -> tuple[dict, str]:
    """EndpointSpec kwargs + update_mask path for a scale-to-zero timeout (0 = never suspend)."""
    if timeout_seconds == 0:
        return {"no_suspension": True}, MASK_NO_SUSPENSION
    if not SUSPEND_MIN_SECONDS <= timeout_seconds <= SUSPEND_MAX_SECONDS:
        raise ValueError(
            f"Scale-to-zero timeout must be 0 (never suspend) or between {SUSPEND_MIN_SECONDS} "
            f"and {SUSPEND_MAX_SECONDS} seconds, got {timeout_seconds}."
        )
    return {"suspend_timeout_duration": Duration(seconds=timeout_seconds)}, MASK_SUSPEND_TIMEOUT


def ha_suspension_error(ep) -> Optional[str]:
    """Automatic suspension is unavailable for endpoints backed by more than one compute."""
    group = (ep.status and ep.status.group) or (ep.spec and ep.spec.group)
    if group is not None and (group.max or 1) > 1:
        return (
            f"Error: {ep.name} is an HA endpoint ({group.max} computes); automatic suspension "
            "is not available for endpoints with more than one compute."
        )
    return None


def operation_name(op) -> Optional[str]:
    """SDK operation wrappers expose ``name()`` as a method; plain objects as an attribute."""
    name = getattr(op, "name", None)
    return name() if callable(name) else name


def op_result(op, wait_seconds: int = 0) -> dict:
    """Describe a long-running endpoint operation, optionally waiting for it to finish.

    A wait that runs out of time is reported as still running (not as an error):
    the operation keeps going server-side.
    """
    name = operation_name(op)
    if wait_seconds <= 0:
        return {"done": False, "operation": name}
    try:
        resource = op.wait(lro.LroOptions(timeout=timedelta(seconds=wait_seconds)))
    except TimeoutError:
        return {"done": False, "operation": name, "waited_seconds": wait_seconds}
    result = {"done": True, "operation": name}
    if hasattr(resource, "as_dict"):
        result["endpoint_state"] = endpoint_summary(resource)
    return result


def create_read_only_endpoint(ws, branch: str, endpoint_id: str, min_cu: Optional[float],
                              max_cu: Optional[float], suspend_timeout_seconds: Optional[int]):
    """``create_endpoint`` for a read-only endpoint (read replica). Blocking."""
    spec = EndpointSpec(
        endpoint_type=EndpointType.ENDPOINT_TYPE_READ_ONLY,
        autoscaling_limit_min_cu=min_cu,
        autoscaling_limit_max_cu=max_cu,
    )
    if suspend_timeout_seconds is not None:
        for key, value in suspension_spec(suspend_timeout_seconds)[0].items():
            setattr(spec, key, value)
    return ws.postgres.create_endpoint(
        parent=branch, endpoint=Endpoint(spec=spec), endpoint_id=endpoint_id
    )


def _suspend_timeout_error(value: Optional[int]) -> Optional[str]:
    if value is not None and 0 < value < SUSPEND_MIN_SECONDS:
        return (
            f"Error: Scale-to-zero timeout must be 0 (never suspend) or between "
            f"{SUSPEND_MIN_SECONDS} and {SUSPEND_MAX_SECONDS} seconds, got {value}."
        )
    return None


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------

_BRANCH_DESCRIPTION = (
    "Branch id. Omit (or 'production'/'main') for the project's default branch."
)
_ENDPOINT_DESCRIPTION = (
    "Endpoint id (e.g. 'primary', 'analytics-ro') or its full resource name "
    "'projects/.../branches/.../endpoints/...' from lakebase_list_endpoints"
)


class ListEndpointsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id to list. Omit to list the endpoints of every branch in the project.",
    )


class CreateEndpointInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    endpoint_name: str = Field(
        ...,
        description=(
            "Id for the new read-only endpoint (e.g., 'analytics-ro'): 3-63 lowercase letters, "
            "digits and hyphens, starting with a letter"
        ),
        pattern=ENDPOINT_ID_PATTERN,
    )
    branch: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    min_cu: Optional[float] = Field(
        default=None,
        description="Minimum compute units (0.5-64). Omit for the project's default endpoint settings.",
        ge=CU_MIN,
        le=CU_MAX,
    )
    max_cu: Optional[float] = Field(
        default=None,
        description="Maximum compute units (0.5-64, at most min_cu + 16). Omit for project default.",
        ge=CU_MIN,
        le=CU_MAX,
    )
    suspend_timeout_seconds: Optional[int] = Field(
        default=None,
        description=(
            "Scale-to-zero inactivity timeout (60-604800 s); 0 = never suspend. "
            "Omit for the project's default endpoint settings."
        ),
        ge=0,
        le=SUSPEND_MAX_SECONDS,
    )
    wait_seconds: int = Field(
        default=120,
        description="Seconds to wait for the endpoint to be ready (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class UpdateEndpointInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    endpoint_name: str = Field(..., description=_ENDPOINT_DESCRIPTION)
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    min_cu: Optional[float] = Field(
        default=None, description="New minimum compute units (0.5-64)", ge=CU_MIN, le=CU_MAX
    )
    max_cu: Optional[float] = Field(
        default=None,
        description="New maximum compute units (0.5-64, at most min_cu + 16)",
        ge=CU_MIN,
        le=CU_MAX,
    )
    scale_to_zero_timeout: Optional[int] = Field(
        default=None,
        description="Idle timeout in seconds before scaling to zero (60-604800). 0 disables scale-to-zero.",
        ge=0,
        le=SUSPEND_MAX_SECONDS,
    )
    disabled: Optional[bool] = Field(
        default=None,
        description=(
            "True suspends the endpoint and refuses connections until set back to False "
            "(stops compute cost without deleting anything)."
        ),
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the update to apply (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class DeleteEndpointInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    endpoint_name: str = Field(
        ..., description=_ENDPOINT_DESCRIPTION + ". Only read-only endpoints can be deleted."
    )
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def register_endpoint_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    def _denied(tool: str) -> Optional[str]:
        if governance:
            allowed, error_msg = governance.check_tool_access(tool)
            if not allowed:
                return f"Error: {error_msg}"
        return None

    @mcp.tool(
        name="lakebase_list_endpoints",
        annotations={
            "title": "List Lakebase Endpoints",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_list_endpoints(params: ListEndpointsInput) -> str:
        """List the compute endpoints of a Lakebase project (every branch) or of one branch.

        Shows each endpoint's id, branch, type (read_write / read_only), state, CU range,
        scale-to-zero timeout, hosts and last active time. Use this to discover
        connection points before connecting or making changes."""
        try:
            ws = la.client()

            def _list():
                if params.branch_name:
                    branches = [la.branch_name(ws, params.project_name, params.branch_name)]
                else:
                    project = la.project_name(ws, params.project_name)
                    branches = [b.name for b in ws.postgres.list_branches(parent=project)]
                return branches, [
                    ep for br in branches for ep in ws.postgres.list_endpoints(parent=br)
                ]

            branches, endpoints = await la.run(_list)
            return json.dumps(
                {
                    "branches": branches,
                    "endpoints": [endpoint_summary(ep) for ep in endpoints],
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_create_endpoint",
        annotations={
            "title": "Create Lakebase Endpoint",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_endpoint(params: CreateEndpointInput) -> str:
        """Create a read-only endpoint (read replica) on a Lakebase branch.

        Each branch already has its read-write endpoint (created with the branch), so
        new endpoints are read-only. They share the branch's storage and get their
        own hostnames and independent autoscaling. Use cases:
        - Read-only analytics endpoint on the production branch
        - Separate endpoint with different CU limits for workload isolation

        To change the read-write endpoint use lakebase_update_endpoint.
        """
        denied = _denied("lakebase_create_endpoint")
        if denied:
            return denied
        error = cu_range_error(params.min_cu, params.max_cu) or _suspend_timeout_error(
            params.suspend_timeout_seconds
        )
        if error:
            return error
        try:
            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch)
            op = await la.run(
                create_read_only_endpoint, ws, branch, params.endpoint_name,
                params.min_cu, params.max_cu, params.suspend_timeout_seconds,
            )
            result = await la.run(op_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "endpoint": f"{branch}/endpoints/{params.endpoint_name}",
                    "type": "read_only",
                    **result,
                    "message": (
                        f"Read-only endpoint '{params.endpoint_name}' "
                        + ("is ready." if result["done"] else "is being created.")
                        + " Use lakebase_list_endpoints to see its host and state."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_update_endpoint",
        annotations={
            "title": "Update Lakebase Endpoint",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_update_endpoint(params: UpdateEndpointInput) -> str:
        """Update an existing Lakebase endpoint: autoscaling limits (min/max CU),
        scale-to-zero timeout, or the disabled flag.

        Only the fields you pass change. The endpoint keeps its hostnames, so
        existing connection strings stay valid. The endpoint type cannot change."""
        denied = _denied("lakebase_update_endpoint")
        if denied:
            return denied
        if all(
            v is None
            for v in (params.min_cu, params.max_cu, params.scale_to_zero_timeout, params.disabled)
        ):
            return json.dumps(
                {
                    "status": "no_change",
                    "message": (
                        "No update parameters provided. Specify at least one of: "
                        "min_cu, max_cu, scale_to_zero_timeout, disabled."
                    ),
                },
                indent=2,
            )
        error = _suspend_timeout_error(params.scale_to_zero_timeout)
        if error:
            return error
        try:
            ws = la.client()
            name = await la.run(
                la.endpoint_name, ws, params.project_name, params.branch_name, params.endpoint_name
            )
            current = await la.run(ws.postgres.get_endpoint, name=name)
            before = endpoint_summary(current)

            new_min = params.min_cu if params.min_cu is not None else before["min_cu"]
            new_max = params.max_cu if params.max_cu is not None else before["max_cu"]
            error = cu_range_error(new_min, new_max)
            if error:
                return error

            spec = EndpointSpec(endpoint_type=endpoint_type(current))
            mask, changes = [], {}
            if params.min_cu is not None:
                spec.autoscaling_limit_min_cu = params.min_cu
                mask.append(MASK_MIN_CU)
                changes["min_cu"] = params.min_cu
            if params.max_cu is not None:
                spec.autoscaling_limit_max_cu = params.max_cu
                mask.append(MASK_MAX_CU)
                changes["max_cu"] = params.max_cu
            if params.scale_to_zero_timeout is not None:
                if params.scale_to_zero_timeout > 0:
                    error = ha_suspension_error(current)
                    if error:
                        return error
                fields, path = suspension_spec(params.scale_to_zero_timeout)
                for key, value in fields.items():
                    setattr(spec, key, value)
                mask.append(path)
                changes["scale_to_zero_timeout"] = params.scale_to_zero_timeout
            if params.disabled is not None:
                spec.disabled = params.disabled
                mask.append(MASK_DISABLED)
                changes["disabled"] = params.disabled

            op = await la.run(
                ws.postgres.update_endpoint,
                name=name,
                endpoint=Endpoint(name=name, spec=spec),
                update_mask=FieldMask(mask),
            )
            result = await la.run(op_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "updated" if result["done"] else "updating",
                    "endpoint": name,
                    "changes": changes,
                    "update_mask": mask,
                    "previous": {k: before[k] for k in (
                        "min_cu", "max_cu", "suspend_timeout_seconds", "disabled")},
                    **result,
                    "message": f"Endpoint '{before['endpoint']}' "
                    + ("updated." if result["done"] else "update in progress."),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_delete_endpoint",
        annotations={
            "title": "Delete Lakebase Endpoint",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_delete_endpoint(params: DeleteEndpointInput) -> str:
        """Delete a read-only Lakebase endpoint (read replica). This is irreversible.

        A branch's read-write endpoint is never deleted by this tool: it goes away
        only with its branch. To stop its compute cost, use lakebase_update_endpoint
        with disabled=true instead."""
        denied = _denied("lakebase_delete_endpoint")
        if denied:
            return denied
        try:
            ws = la.client()
            name = await la.run(
                la.endpoint_name, ws, params.project_name, params.branch_name, params.endpoint_name
            )
            current = await la.run(ws.postgres.get_endpoint, name=name)
            ep_type = endpoint_type(current)
            if ep_type != EndpointType.ENDPOINT_TYPE_READ_ONLY:
                kind = "the branch's read-write endpoint" if (
                    ep_type == EndpointType.ENDPOINT_TYPE_READ_WRITE
                ) else "an endpoint of unknown type"
                return json.dumps(
                    {
                        "status": "refused",
                        "endpoint": name,
                        "message": (
                            f"Cannot delete {kind}. Only read-only endpoints can be deleted; "
                            "a read-write endpoint is removed together with its branch. "
                            "To stop its compute cost, call lakebase_update_endpoint with disabled=true."
                        ),
                    },
                    indent=2,
                )
            op = await la.run(ws.postgres.delete_endpoint, name=name)
            return json.dumps(
                {
                    "status": "deleting",
                    "endpoint": name,
                    "operation": operation_name(op),
                    "message": f"Read-only endpoint '{name.rsplit('/', 1)[-1]}' is being deleted.",
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)
