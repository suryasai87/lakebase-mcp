"""OAuth credentials for Lakebase Postgres, minted for the server's own identity.

On Databricks Apps the identity is the app service principal: its client id
(DATABRICKS_CLIENT_ID, injected by the platform) is the Postgres user, and it
must be registered as a LAKEBASE_OAUTH_V1 role on the branch. Locally it is
whoever the Databricks SDK authenticates as.
"""
import asyncio
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Mint a new token this long before the current one expires. Tokens are only
# checked at login, so open connections are unaffected by expiry.
REFRESH_MARGIN_SECONDS = 300


class OAuthCredentialProvider:
    """Mints and caches Lakebase OAuth tokens for one compute endpoint.

    Pass ``kwargs`` as the psycopg_pool connection kwargs callable so every new
    connection logs in with a valid token.
    """

    def __init__(self, endpoint: str, workspace_client=None):
        self._endpoint = endpoint
        self._ws = workspace_client
        self._user: Optional[str] = None
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def _client(self):
        if self._ws is None:
            from databricks.sdk import WorkspaceClient

            self._ws = WorkspaceClient()
        return self._ws

    def _mint(self) -> tuple[str, str, float]:
        ws = self._client()
        user = (
            self._user
            or os.environ.get("DATABRICKS_CLIENT_ID")
            or ws.current_user.me().user_name
        )
        cred = ws.postgres.generate_database_credential(endpoint=self._endpoint)
        if cred.expire_time is not None:
            expires_at = float(cred.expire_time.ToSeconds())  # epoch, timezone-safe
        else:
            expires_at = time.time() + 3600
        return user, cred.token, expires_at

    async def kwargs(self) -> dict:
        """Connection kwargs (user + password) with a token that is still valid."""
        async with self._lock:
            if not self._token or time.time() > self._expires_at - REFRESH_MARGIN_SECONDS:
                self._user, self._token, self._expires_at = await asyncio.to_thread(self._mint)
                logger.info(
                    f"Minted Lakebase OAuth credential for {self._user} on {self._endpoint}"
                )
            return {"user": self._user, "password": self._token}
