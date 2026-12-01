"""Unit tests for Lakebase OAuth credential minting (app service principal login)."""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from google.protobuf.timestamp_pb2 import Timestamp

from server.credentials import REFRESH_MARGIN_SECONDS, OAuthCredentialProvider
from server.db import _connection_kwargs

ENDPOINT = "projects/p/branches/b/endpoints/primary"


def _ws(tokens, expires_in=3600):
    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="someone@example.com")

    def mint(endpoint):
        assert endpoint == ENDPOINT
        ts = Timestamp()
        ts.FromSeconds(int(time.time()) + expires_in)
        return SimpleNamespace(token=tokens.pop(0), expire_time=ts)

    ws.postgres.generate_database_credential.side_effect = mint
    return ws


class TestOAuthCredentialProvider:
    async def test_app_service_principal_is_the_user(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp-client-id")
        provider = OAuthCredentialProvider(ENDPOINT, workspace_client=_ws(["t1"]))
        assert await provider.kwargs() == {"user": "sp-client-id", "password": "t1"}

    async def test_falls_back_to_current_user(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_CLIENT_ID", raising=False)
        provider = OAuthCredentialProvider(ENDPOINT, workspace_client=_ws(["t1"]))
        assert (await provider.kwargs())["user"] == "someone@example.com"

    async def test_token_cached_until_near_expiry(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        ws = _ws(["t1", "t2"])
        provider = OAuthCredentialProvider(ENDPOINT, workspace_client=ws)
        assert (await provider.kwargs())["password"] == "t1"
        assert (await provider.kwargs())["password"] == "t1"
        assert ws.postgres.generate_database_credential.call_count == 1

    async def test_refreshes_inside_margin(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        ws = _ws(["t1", "t2"], expires_in=REFRESH_MARGIN_SECONDS - 10)
        provider = OAuthCredentialProvider(ENDPOINT, workspace_client=ws)
        assert (await provider.kwargs())["password"] == "t1"
        assert (await provider.kwargs())["password"] == "t2"


class TestConnectionKwargs:
    def test_static_without_credentials(self):
        kwargs = _connection_kwargs()
        assert kwargs["autocommit"] is True and "password" not in kwargs

    async def test_merges_minted_credentials(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp")
        provider = OAuthCredentialProvider(ENDPOINT, workspace_client=_ws(["t1"]))
        kwargs = await _connection_kwargs(provider)()
        assert kwargs["autocommit"] is True
        assert kwargs["user"] == "sp" and kwargs["password"] == "t1"
