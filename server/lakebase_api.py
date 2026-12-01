"""Helpers for the Lakebase Autoscaling REST API (`WorkspaceClient.postgres`).

The public API lives under /api/2.0/postgres/... and addresses resources by
name: projects/{project_id}/branches/{branch_id}/endpoints/{endpoint_id} and
.../databases/{database_id}. Tools accept the friendlier forms people use — a
project id or display name, a branch id (or "production"/"main" for the
project's default branch) — and these helpers turn them into resource names.

SDK calls are blocking, so tools run them through ``run()`` to keep the event
loop free.
"""
import asyncio
from datetime import timedelta
from typing import Any, Callable, Optional

from databricks.sdk.errors import NotFound
from databricks.sdk.service.postgres import EndpointType

from server.auth import LakebaseAuth

# Branch names that mean "the project's default branch" (the pre-v0.6.2 tools
# assumed a branch literally called "production").
DEFAULT_BRANCH_ALIASES = {"", "default", "production", "main"}


def client():
    """Workspace client for the caller's identity (the app service principal on Apps)."""
    return LakebaseAuth().workspace_client


async def run(fn: Callable, *args, **kwargs) -> Any:
    """Run a blocking SDK call in a worker thread."""
    return await asyncio.to_thread(fn, *args, **kwargs)


def to_dict(obj) -> Any:
    """SDK dataclass (or list of them) -> JSON-ready dict."""
    if isinstance(obj, list):
        return [to_dict(o) for o in obj]
    return obj.as_dict() if hasattr(obj, "as_dict") else obj


def project_name(ws, project: str) -> str:
    """Resolve a project id, resource name or display name to ``projects/{id}``."""
    candidate = project if project.startswith("projects/") else f"projects/{project}"
    try:
        return ws.postgres.get_project(name=candidate).name
    except NotFound:
        pass
    matches = [
        p.name
        for p in ws.postgres.list_projects()
        if p.status is not None and p.status.display_name == project
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            f"{len(matches)} projects are named '{project}'; pass the project id instead: "
            + ", ".join(matches)
        )
    raise ValueError(f"Lakebase project '{project}' not found.")


def branch_name(ws, project: str, branch: Optional[str] = None) -> str:
    """Resolve a branch id to ``projects/{id}/branches/{id}``.

    None, "", "default", "production" or "main" resolve to the project's default
    branch unless a branch with that id exists.
    """
    if branch and branch.startswith("projects/"):
        return branch
    proj = project_name(ws, project)
    if branch:
        candidate = f"{proj}/branches/{branch}"
        try:
            return ws.postgres.get_branch(name=candidate).name
        except NotFound:
            if branch.lower() not in DEFAULT_BRANCH_ALIASES:
                raise ValueError(f"Branch '{branch}' not found in {proj}.")
    default = ws.postgres.get_project(name=proj).status.default_branch
    if not default:
        raise ValueError(f"{proj} has no default branch.")
    return default


def endpoint_name(ws, project: str, branch: Optional[str] = None,
                  endpoint: Optional[str] = None) -> str:
    """Resolve to an endpoint resource name; defaults to the branch's read-write endpoint."""
    if endpoint and endpoint.startswith("projects/"):
        return endpoint
    br = branch_name(ws, project, branch)
    if endpoint:
        return f"{br}/endpoints/{endpoint}"
    for ep in ws.postgres.list_endpoints(parent=br):
        ep_type = (ep.status and ep.status.endpoint_type) or (ep.spec and ep.spec.endpoint_type)
        if ep_type == EndpointType.ENDPOINT_TYPE_READ_WRITE:
            return ep.name
    raise ValueError(f"{br} has no read-write endpoint.")


def database_name(ws, project: str, branch: Optional[str] = None,
                  postgres_database: str = "databricks_postgres") -> str:
    """Resolve a Postgres database name to its ``.../databases/{id}`` resource name."""
    br = branch_name(ws, project, branch)
    for db in ws.postgres.list_databases(parent=br):
        if db.status is not None and db.status.postgres_database == postgres_database:
            return db.name
    raise ValueError(f"Database '{postgres_database}' not found on {br}.")


def operation_id(op) -> Optional[str]:
    """Operation resource name (the SDK's operation wrappers expose ``name()`` as a method)."""
    name = getattr(op, "name", None)
    return name() if callable(name) else name


def operation_result(op, wait_seconds: int = 0) -> dict:
    """Describe a long-running operation, optionally waiting for it to finish."""
    if wait_seconds > 0:
        from databricks.sdk.common import lro

        try:
            resource = op.wait(lro.LroOptions(timeout=timedelta(seconds=wait_seconds)))
        except TimeoutError:
            return {
                "done": False,
                "operation": operation_id(op),
                "message": f"Still running after {wait_seconds}s.",
            }
        return {"done": True, "operation": operation_id(op), "result": to_dict(resource)}
    return {"done": False, "operation": operation_id(op)}
