"""Databricks OAuth + Unity Catalog authentication."""
import logging
from typing import Optional

from databricks.sdk import WorkspaceClient
from databricks.sdk.credentials_provider import ModelServingUserCredentials

logger = logging.getLogger(__name__)


class LakebaseAuth:
    """Manages authentication to Databricks and Lakebase."""

    def __init__(self, obo: bool = True):
        if obo:
            self._ws = WorkspaceClient(credentials_strategy=ModelServingUserCredentials())
        else:
            self._ws = WorkspaceClient()

    @property
    def workspace_client(self) -> WorkspaceClient:
        return self._ws

    async def generate_database_credential(
        self, project_name: str, branch_name: Optional[str] = None,
        endpoint_name: Optional[str] = None,
    ) -> dict:
        """Generate a short-lived OAuth token for Lakebase PostgreSQL access.

        ``project_name`` is a project id or display name. ``branch_name`` defaults to
        the project's default branch ("production"/"main" also mean the default
        branch), and ``endpoint_name`` defaults to that branch's read-write endpoint.
        A full ``projects/.../endpoints/...`` name may be passed as ``endpoint_name``.

        Returns a token (at most 1 hour) usable as the PG password or Data API Bearer
        token for the caller's identity. Token expiry is checked only at login; open
        connections stay alive.
        """
        # Imported here: server.lakebase_api imports this module.
        from server import lakebase_api as la

        try:
            endpoint = await la.run(
                la.endpoint_name, self._ws, project_name, branch_name, endpoint_name
            )
            cred = await la.run(self._ws.postgres.generate_database_credential, endpoint=endpoint)
            return {
                "token": cred.token or "",
                "expire_time": cred.expire_time.ToJsonString() if cred.expire_time else "",
                "endpoint": endpoint,
            }
        except Exception as e:
            logger.error(f"Failed to generate database credential: {e}")
            raise

    def check_uc_permission(
        self, catalog: str, schema: str, table: str = None
    ) -> bool:
        """Verify Unity Catalog permissions for the current user."""
        try:
            target = f"{catalog}.{schema}"
            if table:
                target = f"{target}.{table}"
            grants = self._ws.grants.get_effective(
                securable_type="TABLE" if table else "SCHEMA",
                full_name=target,
            )
            return len(grants.privilege_assignments) > 0
        except Exception:
            return False
