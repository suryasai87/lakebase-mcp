"""Lakebase compute management tools — status, autoscaling, scale-to-zero, read replicas.

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``). A branch's
compute is its endpoints: one read-write endpoint plus optional read-only
endpoints (read replicas). Tools default to the branch's read-write endpoint.

The API has no compute-metrics or restart method, so the v0.3.0
``lakebase_get_compute_metrics`` and ``lakebase_restart_compute`` tools were removed
in v0.6.2.
"""
import json
import secrets
from typing import Literal, Optional

from databricks.sdk.common.types.fieldmask import FieldMask
from databricks.sdk.service.postgres import Endpoint, EndpointSpec
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, field_validator

from server import lakebase_api as la
from server.governance.policy import GovernancePolicy
from server.tools.endpoints import (
    CU_MAX,
    CU_MIN,
    ENDPOINT_ID_PATTERN,
    MASK_MAX_CU,
    MASK_MIN_CU,
    SUSPEND_MAX_SECONDS,
    SUSPEND_MIN_SECONDS,
    create_read_only_endpoint,
    cu_range_error,
    endpoint_summary,
    endpoint_type,
    ha_suspension_error,
    op_result,
    suspension_spec,
)
from server.utils.errors import handle_error

# v0.3.0 client-side tier ceilings. The Postgres API has no tier concept (its own
# ceiling is 64 CU), so these apply only when the caller names a tier.
TIER_CU_LIMITS = {"standard": 16.0, "premium": 32.0}

_BRANCH_DESCRIPTION = (
    "Branch id. Omit (or 'production'/'main') for the project's default branch."
)
_ENDPOINT_DESCRIPTION = (
    "Endpoint id or full resource name. Omit for the branch's read-write endpoint."
)


class GetComputeStatusInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    endpoint_name: Optional[str] = Field(
        default=None,
        description="Endpoint id or full resource name. Omit to show every endpoint of the branch.",
    )


class ConfigureAutoscalingInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    endpoint_name: Optional[str] = Field(default=None, description=_ENDPOINT_DESCRIPTION)
    min_cu: float = Field(
        ..., description="Minimum compute units (0.5 to 64)", ge=CU_MIN, le=CU_MAX
    )
    max_cu: float = Field(
        ..., description="Maximum compute units (min_cu to min_cu+16, at most 64)", ge=CU_MIN, le=CU_MAX
    )
    enable_autoscaling: bool = Field(
        default=True,
        description=(
            "False = fixed-size compute. The API models a fixed size as min_cu == max_cu, "
            "so pass equal values."
        ),
    )
    tier: Optional[Literal["standard", "premium"]] = Field(
        default=None,
        description=(
            "Optional client-side ceiling: 'standard' (max 16 CU) or 'premium' (max 32 CU). "
            "Omit to apply only the API's own limits."
        ),
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the change to apply (0 = return the operation at once)",
        ge=0,
        le=600,
    )

    @field_validator("tier", mode="before")
    @classmethod
    def _lower_tier(cls, v):
        return v.strip().lower() if isinstance(v, str) else v


class ConfigureScaleToZeroInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    endpoint_name: Optional[str] = Field(default=None, description=_ENDPOINT_DESCRIPTION)
    enabled: bool = Field(..., description="Enable or disable scale-to-zero")
    timeout_seconds: int = Field(
        default=300,
        description="Inactivity timeout before suspending (60-604800 seconds); used when enabled",
        ge=SUSPEND_MIN_SECONDS,
        le=SUSPEND_MAX_SECONDS,
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the change to apply (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class CreateReadReplicaInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(default=None, description=_BRANCH_DESCRIPTION)
    replica_name: Optional[str] = Field(
        default=None,
        description=(
            "Endpoint id for the replica (3-63 lowercase letters, digits, hyphens; starts with a "
            "letter). Omit to generate one like 'read-replica-1a2b3c'."
        ),
        pattern=ENDPOINT_ID_PATTERN,
    )
    min_cu: float = Field(
        default=0.5, description="Min CU for replica autoscaling", ge=CU_MIN, le=CU_MAX
    )
    max_cu: float = Field(
        default=4, description="Max CU for replica autoscaling", ge=CU_MIN, le=CU_MAX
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
        description="Seconds to wait for the replica to be ready (0 = return the operation at once)",
        ge=0,
        le=600,
    )


def register_compute_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_get_compute_status",
        annotations={
            "title": "Get Compute Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_get_compute_status(params: GetComputeStatusInput) -> str:
        """Get the compute status of a Lakebase branch: its read-write endpoint and any
        read replicas.

        For each endpoint returns:
        - State: ACTIVE, IDLE (suspended by scale-to-zero), INIT, DEGRADED, plus any
          pending transition
        - Autoscaling range (min/max CU) and whether the compute is fixed-size
        - Scale-to-zero timeout (absent = never suspends) and the disabled flag
        - Hosts (direct and pooled) and the last active time
        """
        try:
            ws = la.client()
            if params.endpoint_name:
                name = await la.run(
                    la.endpoint_name, ws, params.project_name, params.branch_name,
                    params.endpoint_name,
                )
                branch = name.rsplit("/endpoints/", 1)[0]
                endpoints = [await la.run(ws.postgres.get_endpoint, name=name)]
            else:
                branch = await la.run(la.branch_name, ws, params.project_name, params.branch_name)
                endpoints = await la.run(lambda: list(ws.postgres.list_endpoints(parent=branch)))
            out = {"branch": branch, "endpoints": [endpoint_summary(ep) for ep in endpoints]}
            if not endpoints:
                out["message"] = "This branch has no compute endpoints."
            return json.dumps(out, indent=2, default=str)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_configure_autoscaling",
        annotations={
            "title": "Configure Compute Autoscaling",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_configure_autoscaling(
        params: ConfigureAutoscalingInput,
    ) -> str:
        """Configure autoscaling limits for a Lakebase compute endpoint (default: the
        branch's read-write endpoint).

        Autoscaling adjusts compute units (CU) between min_cu and max_cu with load.

        Rules (Lakebase Postgres API):
        - Each CU = ~2 GB RAM + proportional CPU
        - 0.5 to 64 CU, min_cu <= max_cu
        - max_cu - min_cu cannot exceed 16 CU
        - min_cu == max_cu gives a fixed-size compute
        - The endpoint keeps its hostnames, so connection strings stay valid

        Example: min_cu=1, max_cu=8 gives a 2-16 GB RAM range.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_configure_autoscaling")
            if not allowed:
                return f"Error: {error_msg}"
        # Tier-specific CU ceiling validation (opt-in; see TIER_CU_LIMITS)
        if params.tier:
            max_allowed = TIER_CU_LIMITS[params.tier]
            if params.max_cu > max_allowed:
                return (
                    f"Error: max_cu ({params.max_cu}) exceeds the "
                    f"{params.tier} tier limit of {max_allowed} CU. "
                    f"Reduce max_cu to {max_allowed} or use a higher tier."
                )
            if params.min_cu > max_allowed:
                return (
                    f"Error: min_cu ({params.min_cu}) exceeds the "
                    f"{params.tier} tier limit of {max_allowed} CU."
                )
        error = cu_range_error(params.min_cu, params.max_cu)
        if error:
            return error
        if not params.enable_autoscaling and params.min_cu != params.max_cu:
            return (
                "Error: enable_autoscaling=False means a fixed-size compute, which the API "
                f"models as min_cu == max_cu. Got min_cu={params.min_cu}, max_cu={params.max_cu}."
            )
        try:
            ws = la.client()
            name = await la.run(
                la.endpoint_name, ws, params.project_name, params.branch_name, params.endpoint_name
            )
            current = await la.run(ws.postgres.get_endpoint, name=name)
            before = endpoint_summary(current)
            mask = [MASK_MIN_CU, MASK_MAX_CU]
            op = await la.run(
                ws.postgres.update_endpoint,
                name=name,
                endpoint=Endpoint(
                    name=name,
                    spec=EndpointSpec(
                        endpoint_type=endpoint_type(current),
                        autoscaling_limit_min_cu=params.min_cu,
                        autoscaling_limit_max_cu=params.max_cu,
                    ),
                ),
                update_mask=FieldMask(mask),
            )
            result = await la.run(op_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "configured" if result["done"] else "configuring",
                    "endpoint": name,
                    "update_mask": mask,
                    "autoscaling_enabled": params.min_cu != params.max_cu,
                    "min_cu": params.min_cu,
                    "max_cu": params.max_cu,
                    "ram_range": f"{params.min_cu * 2:g} - {params.max_cu * 2:g} GB",
                    "previous": {"min_cu": before["min_cu"], "max_cu": before["max_cu"]},
                    **result,
                    "message": "Autoscaling limits change without moving the endpoint's hostnames.",
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_configure_scale_to_zero",
        annotations={
            "title": "Configure Scale-to-Zero",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_configure_scale_to_zero(
        params: ConfigureScaleToZeroInput,
    ) -> str:
        """Configure scale-to-zero for a Lakebase compute endpoint (default: the branch's
        read-write endpoint).

        When enabled, the compute suspends after the inactivity timeout (60 s to 7 days),
        reducing compute cost to zero; the next connection resumes it and the hostnames
        stay the same. When disabled, the compute never suspends.

        Recommended settings:
        - Dev/test: enabled=True, timeout=60s (aggressive cost savings)
        - Staging: enabled=True, timeout=300s (balance)
        - Production: enabled=False (always-on for lowest latency)

        HA endpoints (more than one compute) cannot use scale-to-zero.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_configure_scale_to_zero")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            name = await la.run(
                la.endpoint_name, ws, params.project_name, params.branch_name, params.endpoint_name
            )
            current = await la.run(ws.postgres.get_endpoint, name=name)
            if params.enabled:
                error = ha_suspension_error(current)
                if error:
                    return error
            before = endpoint_summary(current)
            fields, path = suspension_spec(params.timeout_seconds if params.enabled else 0)
            op = await la.run(
                ws.postgres.update_endpoint,
                name=name,
                endpoint=Endpoint(
                    name=name, spec=EndpointSpec(endpoint_type=endpoint_type(current), **fields)
                ),
                update_mask=FieldMask([path]),
            )
            result = await la.run(op_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "configured" if result["done"] else "configuring",
                    "endpoint": name,
                    "update_mask": [path],
                    "scale_to_zero_enabled": params.enabled,
                    "timeout_seconds": params.timeout_seconds if params.enabled else None,
                    "previous": {
                        "scale_to_zero_enabled": before["scale_to_zero"],
                        "timeout_seconds": before["suspend_timeout_seconds"],
                    },
                    **result,
                    "message": (
                        f"Compute will suspend after {params.timeout_seconds}s of inactivity."
                        if params.enabled
                        else "Scale-to-zero disabled. Compute will remain active."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_create_read_replica",
        annotations={
            "title": "Create Read Replica",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_read_replica(
        params: CreateReadReplicaInput,
    ) -> str:
        """Create a read replica (read-only endpoint) for a Lakebase branch.

        Read replicas share the branch's storage layer — no data duplication.
        Ideal for:
        - Offloading analytics/reporting queries from the primary
        - Agent read-heavy workloads (data exploration, profiling)
        - Horizontal read scaling for high-concurrency applications

        The replica gets its own hostnames and autoscaling compute (independent
        from the read-write endpoint).
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_read_replica")
            if not allowed:
                return f"Error: {error_msg}"
        error = cu_range_error(params.min_cu, params.max_cu)
        if error:
            return error
        timeout = params.suspend_timeout_seconds
        if timeout is not None and 0 < timeout < SUSPEND_MIN_SECONDS:
            return (
                f"Error: suspend_timeout_seconds must be 0 (never suspend) or between "
                f"{SUSPEND_MIN_SECONDS} and {SUSPEND_MAX_SECONDS}, got {timeout}."
            )
        try:
            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch_name)
            replica_id = params.replica_name or f"read-replica-{secrets.token_hex(3)}"
            op = await la.run(
                create_read_only_endpoint, ws, branch, replica_id,
                params.min_cu, params.max_cu, timeout,
            )
            result = await la.run(op_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "endpoint": f"{branch}/endpoints/{replica_id}",
                    "type": "read_only",
                    "min_cu": params.min_cu,
                    "max_cu": params.max_cu,
                    **result,
                    "message": (
                        "Read replica "
                        + ("is ready" if result["done"] else "is being created")
                        + ". It shares storage with the read-write endpoint (no data "
                        "duplication). Use lakebase_get_compute_status to see its host and state."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)
