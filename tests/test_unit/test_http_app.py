"""Regression: the HTTP app serves MCP at /mcp and health checks at / and /health.

Before v0.6.1 the MCP app was mounted inside another Starlette app: /mcp
returned 404 and /mcp/mcp returned 500 ("Task group is not initialized")
because the streamable-HTTP session manager was never started.
"""
import json

from starlette.testclient import TestClient

HEADERS = {"accept": "application/json, text/event-stream"}


def _rpc(method, params=None, id_=1):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


def _payload(response):
    """Decode a JSON or single-event SSE response body."""
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [l[5:].strip() for l in response.text.splitlines() if l.startswith("data:")]
        return json.loads(data[-1])
    return response.json()


def test_http_app_serves_health_and_mcp():
    from server.main import build_http_app
    from server.governance.tool_guard import TOOL_CATEGORIES

    with TestClient(build_http_app()) as client:
        for path in ("/", "/health"):
            r = client.get(path)
            assert r.status_code == 200
            assert r.json()["status"] == "ok"

        init = client.post("/mcp", headers=HEADERS, json=_rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }))
        assert init.status_code == 200
        assert _payload(init)["result"]["serverInfo"]["name"] == "lakebase_mcp"

        tools = client.post("/mcp", headers=HEADERS, json=_rpc("tools/list", id_=2))
        assert tools.status_code == 200
        names = {t["name"] for t in _payload(tools)["result"]["tools"]}
        registered = {t for ts in TOOL_CATEGORIES.values() for t in ts} - {"lakebase_append_insight"}
        assert registered <= names


def test_governance_denial_reaches_the_client(monkeypatch):
    """A tool denied by the tool profile returns an isError result with the reason."""
    import importlib

    monkeypatch.setenv("LAKEBASE_TOOL_PROFILE", "read_only")
    monkeypatch.setenv("LAKEBASE_SQL_PROFILE", "read_only")
    import server.main as main_module
    main_module = importlib.reload(main_module)
    try:
        with TestClient(main_module.build_http_app()) as client:
            r = client.post("/mcp", headers=HEADERS, json=_rpc("tools/call", {
                "name": "lakebase_create_project",
                "arguments": {"params": {"project_name": "denied-project"}},
            }))
            result = _payload(r)["result"]
            assert result["isError"] is True
            assert "not permitted" in result["content"][0]["text"]
    finally:
        monkeypatch.delenv("LAKEBASE_TOOL_PROFILE")
        monkeypatch.delenv("LAKEBASE_SQL_PROFILE")
        importlib.reload(main_module)
