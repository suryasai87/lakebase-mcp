"""Lakebase branching tools — leveraging Neon's copy-on-write architecture.

Uses the public Lakebase Autoscaling API (``WorkspaceClient.postgres``).
"""
import json
from datetime import timedelta
from google.protobuf.duration_pb2 import Duration
from pydantic import BaseModel, Field, ConfigDict
from typing import Optional
from mcp.server.fastmcp import FastMCP
from databricks.sdk.service.postgres import Branch, BranchSpec
from server import lakebase_api as la
from server.utils.errors import handle_error
from server.governance.policy import GovernancePolicy

BRANCH_ID_PATTERN = r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"


class CreateBranchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(
        ..., description="Lakebase project id or display name to branch from"
    )
    branch_name: str = Field(
        ...,
        description=(
            "Id for the new branch (e.g., 'feature-user-auth', 'migration-v2'): "
            "lowercase letters, digits and hyphens, starting with a letter"
        ),
        pattern=BRANCH_ID_PATTERN,
    )
    parent_branch: Optional[str] = Field(
        default=None,
        description="Parent branch id to fork from. Defaults to the project's default branch.",
    )
    ttl_hours: Optional[int] = Field(
        default=None,
        description="Delete the branch automatically after this many hours. Omit to keep it.",
        ge=1,
        le=24 * 30,
    )
    wait_seconds: int = Field(
        default=120,
        description="Seconds to wait for the branch to be ready (0 = return the operation at once)",
        ge=0,
        le=600,
    )


class ListBranchesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")


class DeleteBranchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: str = Field(
        ..., description="Branch id to delete (the default and protected branches cannot be deleted)"
    )


def _branch_summary(b) -> dict:
    d = b.as_dict()
    st = d.get("status", {})
    return {
        "branch": d["name"].rsplit("/", 1)[-1],
        "name": d["name"],
        "default": bool(st.get("default")),
        "protected": bool(st.get("is_protected")),
        "state": st.get("current_state"),
        "source_branch": st.get("source_branch") or d.get("spec", {}).get("source_branch"),
        "logical_size_bytes": st.get("logical_size_bytes"),
        "created": d.get("create_time"),
        "expires": st.get("expire_time"),
    }


def register_branching_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_create_branch",
        annotations={
            "title": "Create Database Branch",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_branch(params: CreateBranchInput) -> str:
        """Create a copy-on-write branch of a Lakebase project.

        Branches are instant, cost-effective clones — they share the same underlying
        data until writes diverge. Each branch gets its own read-write compute.
        Perfect for:
        - Feature development (branch per git branch)
        - Safe schema migrations (test on branch before merging)
        - Data experiments and A/B testing
        - Agent sandbox environments
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_branch")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            parent = await la.run(la.branch_name, ws, project, params.parent_branch)
            spec = BranchSpec(source_branch=parent)
            if params.ttl_hours:
                spec.ttl = Duration()
                spec.ttl.FromTimedelta(timedelta(hours=params.ttl_hours))
            else:
                spec.no_expiry = True
            op = await la.run(
                ws.postgres.create_branch,
                parent=project,
                branch=Branch(spec=spec),
                branch_id=params.branch_name,
            )
            result = await la.run(la.operation_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "branch": f"{project}/branches/{params.branch_name}",
                    "parent": parent,
                    **result,
                    "message": (
                        f"Branch '{params.branch_name}' "
                        + ("is ready" if result["done"] else "is being created")
                        + " with its own read-write compute. "
                        "Use lakebase_get_connection_string to connect."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_list_branches",
        annotations={
            "title": "List Database Branches",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_list_branches(params: ListBranchesInput) -> str:
        """List all branches of a Lakebase project: id, default/protected flags,
        state, source branch, logical size, creation and expiry time."""
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            branches = await la.run(lambda: list(ws.postgres.list_branches(parent=project)))
            return json.dumps(
                {"project": project, "branches": [_branch_summary(b) for b in branches]},
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_delete_branch",
        annotations={
            "title": "Delete Database Branch",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_delete_branch(params: DeleteBranchInput) -> str:
        """Delete a Lakebase database branch. This is irreversible.
        The project's default branch and protected branches cannot be deleted."""
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_delete_branch")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            ws = la.client()
            project = await la.run(la.project_name, ws, params.project_name)
            name = (
                params.branch_name
                if params.branch_name.startswith("projects/")
                else f"{project}/branches/{params.branch_name}"
            )
            branch = await la.run(ws.postgres.get_branch, name=name)
            if branch.status and branch.status.default:
                return "Error: Cannot delete the project's default branch."
            if branch.status and branch.status.is_protected:
                return "Error: Cannot delete a protected branch."
            op = await la.run(ws.postgres.delete_branch, name=name)
            return json.dumps(
                {"status": "deleting", "branch": name, "operation": la.operation_id(op)},
                indent=2,
            )
        except Exception as e:
            return handle_error(e)
