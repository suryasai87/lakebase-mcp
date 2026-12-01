"""Lakebase MCP Server — main entry point.

Merged: base server + autoscaling compute tools + replica pool initialization.
60 tools, 5 prompts, 1 resource, dual-layer governance, UC permissions, Data API, observability.
"""
import os
import time
import logging
from contextlib import asynccontextmanager
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.responses import JSONResponse
from server.config import config
from server.db import pool
from server.credentials import OAuthCredentialProvider
from server.governance.policy import build_governance_policy
from server.observability import record_span, OperationType

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _build_conninfo(host: str, port: int) -> str:
    """Build psycopg conninfo string.

    Authentication is handled externally via:
    - .pgpass file (local dev with oauth_auto_token_rotation)
    - Databricks SP token (on Databricks Apps, set PGPASSWORD or .pgpass)
    - LAKEBASE_PG_USER / LAKEBASE_PG_PASSWORD env vars (explicit)
    """
    parts = [
        f"host={host}",
        f"port={port}",
        f"dbname={config.lakebase_database}",
        f"sslmode=require",
        f"connect_timeout={config.query_timeout_seconds}",
        "application_name=lakebase_mcp",
    ]

    pg_user = os.environ.get("LAKEBASE_PG_USER", "")
    pg_password = os.environ.get("LAKEBASE_PG_PASSWORD", "")

    if pg_user:
        parts.append(f"user={pg_user}")
    if pg_password:
        parts.append(f"password={pg_password}")

    return " ".join(parts)


@asynccontextmanager
async def pool_lifespan():
    """Open the Lakebase pool for the duration of the block.

    No-op if the pool is already open, so the HTTP app can open it once at
    startup while the per-session MCP lifespan reuses it.
    """
    if pool.initialized:
        yield
        return

    if config.lakebase_host:
        primary_conninfo = _build_conninfo(config.lakebase_host, config.lakebase_port)
        replica_conninfo = None
        if config.replica_host:
            replica_conninfo = _build_conninfo(config.replica_host, config.replica_port)

        # Mint OAuth credentials for our own identity unless a password is given.
        credentials = replica_credentials = None
        if not os.environ.get("LAKEBASE_PG_PASSWORD"):
            if config.lakebase_endpoint:
                credentials = OAuthCredentialProvider(config.lakebase_endpoint)
            if config.replica_endpoint:
                replica_credentials = OAuthCredentialProvider(config.replica_endpoint)

        try:
            await pool.initialize(
                primary_conninfo,
                replica_conninfo=replica_conninfo,
                credentials=credentials,
                replica_credentials=replica_credentials,
            )
            logger.info("Lakebase MCP Server started (autoscaling-aware, pool connected)")
        except Exception as e:
            logger.warning(
                f"Pool initialization failed (tools will retry on first call): {e}"
            )
    else:
        logger.info(
            "Lakebase MCP Server started (no LAKEBASE_HOST set — "
            "compute/schema tools available, query tools will fail until configured)"
        )

    try:
        yield
    finally:
        try:
            await pool.close()
        except Exception:
            pass
        logger.info("Lakebase MCP Server stopped")


@asynccontextmanager
async def app_lifespan(_server: FastMCP):
    """MCP server lifespan. FastMCP calls it with the server instance.

    With stateless HTTP it runs per request, so it reuses the pool opened by
    build_http_app(); for stdio it opens the pool for the session.
    """
    async with pool_lifespan():
        yield {"pool": pool}


# Databricks Apps injects DATABRICKS_APP_PORT; APP_PORT is kept for local runs.
_port = int(os.environ.get("DATABRICKS_APP_PORT") or os.environ.get("APP_PORT", "8000"))

mcp = FastMCP(
    "lakebase_mcp",
    lifespan=app_lifespan,
    stateless_http=True,
    host="0.0.0.0",
    port=_port,
)

# Build governance policy (env vars + optional YAML)
governance = build_governance_policy()

# Register all tool modules
from server.tools.query import register_query_tools
from server.tools.schema import register_schema_tools
from server.tools.instance import register_instance_tools
from server.tools.branching import register_branching_tools
from server.tools.endpoints import register_endpoint_tools
from server.tools.compute import register_compute_tools
from server.tools.migration import register_migration_tools
from server.tools.sync import register_sync_tools
from server.tools.synced_tables import register_synced_table_tools
from server.tools.monitoring import register_monitoring_tools
from server.tools.quality import register_quality_tools
from server.tools.feature_store import register_feature_store_tools
from server.tools.uc_governance import register_uc_governance_tools
from server.tools.data_api import register_data_api_tools
from server.tools.roles import register_role_tools
from server.tools.observability import register_observability_tools
from server.tools.query_optimization import register_query_optimization_tools
from server.resources.insights import register_insight_resources
from server.prompts.templates import register_prompts

register_query_tools(mcp, governance)   # SQL governance via GovernancePolicy
register_schema_tools(mcp)
register_instance_tools(mcp, governance)   # Tool governance for project writes
register_branching_tools(mcp, governance)   # Tool governance for branch writes
register_endpoint_tools(mcp, governance)   # Tool governance for endpoint writes
register_compute_tools(mcp, governance)     # Tool governance for compute writes
register_migration_tools(mcp, governance)   # Tool governance for migration ops
register_sync_tools(mcp, governance)        # Tool governance for sync writes
register_synced_table_tools(mcp, governance)  # Tool governance for synced table writes
register_monitoring_tools(mcp)
register_quality_tools(mcp)
register_feature_store_tools(mcp)
register_uc_governance_tools(mcp)       # UC permissions & governance tools
register_data_api_tools(mcp, governance)    # Data API REST tools
register_role_tools(mcp, governance)        # Role management & Data API access setup
register_observability_tools(mcp, governance)  # Performance metrics & server health
register_query_optimization_tools(mcp)  # Slow query analysis & index usage
register_insight_resources(mcp)
register_prompts(mcp)


def _apply_tool_governance(mcp_instance: FastMCP):
    """Apply tool-level governance middleware by wrapping ToolManager.call_tool.

    Intercepts every tool invocation to check tool access permissions
    before the handler executes. Only active when tool governance is configured
    (tool_profile, tool_allowed, or tool_denied env vars are set).
    """
    if not governance.tool_policy.allowed_tools and not governance.tool_policy.denied_tools:
        logger.info("Tool-level governance: inactive (no tool restrictions configured)")
        return

    original_call_tool = mcp_instance._tool_manager.call_tool

    async def governed_call_tool(name, arguments, context=None, convert_result=False):
        allowed, error_msg = governance.check_tool_access(name)
        if not allowed:
            # Raise rather than return: tools declare an output schema, so a raw
            # content list fails output validation and the reason never reaches
            # the client. FastMCP turns ToolError into an isError result.
            raise ToolError(f"Error: {error_msg}")
        t0 = time.perf_counter()
        success = True
        try:
            result = await original_call_tool(name, arguments, context, convert_result)
            return result
        except Exception:
            success = False
            raise
        finally:
            duration = (time.perf_counter() - t0) * 1000
            record_span(OperationType.TOOL_CALL, name, duration, success=success)

    mcp_instance._tool_manager.call_tool = governed_call_tool
    logger.info(
        f"Tool-level governance: active "
        f"(allow={len(governance.tool_policy.allowed_tools)}, "
        f"deny={len(governance.tool_policy.denied_tools)})"
    )


_apply_tool_governance(mcp)


# ---------------------------------------------------------------------------
# Health endpoint — Databricks Apps proxy checks this to confirm the app is up.
# Without a 200 response on /, the proxy returns 502 "App Not Available".
# ---------------------------------------------------------------------------
@mcp.custom_route("/", methods=["GET"])
@mcp.custom_route("/health", methods=["GET"])
async def _health(request):
    return JSONResponse({"status": "ok", "service": "lakebase-mcp"})


def build_http_app():
    """Starlette app serving the MCP endpoint at /mcp plus the health routes.

    Reuses FastMCP's routes and starts its streamable-HTTP session manager in
    the app lifespan; mounting the MCP app inside another Starlette app skipped
    that (500 "Task group is not initialized") and doubled the path to /mcp/mcp.
    The Lakebase pool is opened once here rather than per stateless request.
    """
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware

    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with pool_lifespan(), mcp.session_manager.run():
            yield

    return Starlette(
        routes=mcp_app.routes,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["*"],
                allow_headers=["*"],
            ),
        ],
        lifespan=lifespan,
    )


def main():
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Lakebase MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="MCP transport protocol (default: streamable-http)",
    )
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    uvicorn.run(build_http_app(), host="0.0.0.0", port=_port)


if __name__ == "__main__":
    main()
