"""Lakebase Postgres role management and Data API access setup.

Identity roles (users, service principals, groups) are created and listed
through the Lakebase Autoscaling API (``WorkspaceClient.postgres``). A plain SQL
``CREATE ROLE`` for a Databricks identity makes a password role that the
identity's OAuth token cannot log in to.

The Data API grants (role -> authenticator, schema and table privileges) are
plain Postgres GRANTs and run over the server's own database connection.

Ref: https://docs.databricks.com/aws/en/oltp/projects/authentication
     https://docs.databricks.com/aws/en/oltp/projects/data-api
"""

import json
import re
from typing import Literal, Optional

from databricks.sdk.service.postgres import (
    Role,
    RoleAuthMethod,
    RoleIdentityType,
    RoleRoleSpec,
)
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, model_validator

from server import lakebase_api as la
from server.db import pool
from server.governance.policy import GovernancePolicy
from server.utils.errors import handle_error

ROLE_ID_PATTERN = r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"
ROLE_ID_PREFIX = {"USER": "user", "SERVICE_PRINCIPAL": "sp", "GROUP": "group"}
SYSTEM_ROLE_PREFIXES = ("databricks_", "cloud_", "pg_")
SYSTEM_ROLES = {"authenticator", "anon", "anonymous"}
TablePrivilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE"]


class CreateDBRoleInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: Optional[str] = Field(
        default=None,
        description="Lakebase project id or display name (required for method='api')",
    )
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id. Defaults to the project's default branch.",
    )
    identity_name: str = Field(
        ...,
        description=(
            "Databricks identity, used as the Postgres role name: email for USER, "
            "application (client) id for SERVICE_PRINCIPAL, or group name for GROUP"
        ),
    )
    identity_type: Literal["USER", "SERVICE_PRINCIPAL", "GROUP"] = Field(
        ...,
        description="Identity type: USER, SERVICE_PRINCIPAL, or GROUP",
    )
    role_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of the role resource (lowercase letters, digits and hyphens, starting "
            "with a letter). Defaults to a slug of the identity, e.g. 'sp-8c01cfb1-...'."
        ),
        pattern=ROLE_ID_PATTERN,
    )
    method: Literal["api", "sql"] = Field(
        default="api",
        description=(
            "'api' (default): create the role through the Lakebase API on the given "
            "project/branch. 'sql': run databricks_create_role() over the server's database "
            "connection; the Data API docs require SQL-created roles for roles that will "
            "be granted to authenticator."
        ),
    )
    wait_seconds: int = Field(
        default=60,
        description="Seconds to wait for the role to be created (method='api'; 0 = don't wait)",
        ge=0,
        le=600,
    )

    @model_validator(mode="after")
    def _project_for_api(self):
        if self.method == "api" and not self.project_name:
            raise ValueError("project_name is required when method='api'")
        return self


class SetupDataAPIAccessInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    identity_name: str = Field(
        ...,
        description="Postgres role name of the identity (email, SP application id, or group name)",
        min_length=1,
        max_length=128,
    )
    schema_name: str = Field(
        default="public",
        description="Schema to grant access on (default: public)",
        min_length=1,
        max_length=63,
    )
    privileges: list[TablePrivilege] = Field(
        default=["SELECT"],
        description=(
            "Privileges to grant: SELECT, INSERT, UPDATE, DELETE. "
            "Use ['SELECT'] for read-only access."
        ),
        min_length=1,
    )
    grant_sequences: bool = Field(
        default=True,
        description="Also grant USAGE on all sequences in the schema",
    )
    grant_functions: bool = Field(
        default=False,
        description="Also grant EXECUTE on all functions in the schema (for RPC)",
    )


class GenerateCredentialInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id. Defaults to the project's default branch.",
    )
    endpoint_name: Optional[str] = Field(
        default=None,
        description=(
            "Endpoint id (or full resource name). Defaults to the branch's read-write endpoint."
        ),
    )
    redact: bool = Field(
        default=True,
        description="Redact token in output (default: True). Set False for full token.",
    )


class ListDBRolesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    project_name: str = Field(..., description="Lakebase project id or display name")
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch id. Defaults to the project's default branch.",
    )
    include_system: bool = Field(
        default=False,
        description="Include system roles (authenticator, anonymous, databricks_*, pg_*, cloud_*)",
    )


def _role_id_for(identity_name: str, identity_type: str) -> str:
    """Slug that satisfies the role_id pattern (a raw UUID or email does not)."""
    slug = re.sub(r"[^a-z0-9]+", "-", identity_name.lower()).strip("-")
    role_id = f"{ROLE_ID_PREFIX[identity_type]}-{slug}" if slug else ROLE_ID_PREFIX[identity_type] + "-role"
    return role_id[:63].rstrip("-")


def _quote_ident(name: str) -> str:
    """Quote a Postgres identifier (doubling embedded quotes)."""
    return '"' + name.replace('"', '""') + '"'


def _op_name(op) -> Optional[str]:
    """SDK operation wrappers expose ``name()`` as a method."""
    name = getattr(op, "name", None)
    return name() if callable(name) else name


def _operation_result(op, wait_seconds: int) -> dict:
    try:
        result = la.operation_result(op, wait_seconds)
    except TimeoutError:
        result = {"done": False}
    result["operation"] = _op_name(op)
    return result


def _role_summary(r) -> dict:
    d = r.as_dict()
    st = d.get("status") or d.get("spec") or {}
    return {
        "role_id": d.get("name", "").rsplit("/", 1)[-1] or st.get("role_id"),
        "name": d.get("name"),
        "postgres_role": st.get("postgres_role"),
        "identity_type": st.get("identity_type"),
        "auth_method": st.get("auth_method"),
        "membership_roles": st.get("membership_roles", []),
        "attributes": st.get("attributes", {}),
        "created": d.get("create_time"),
    }


def _is_system_role(postgres_role: Optional[str]) -> bool:
    name = postgres_role or ""
    return name in SYSTEM_ROLES or name.startswith(SYSTEM_ROLE_PREFIXES)


def register_role_tools(mcp: FastMCP, governance: GovernancePolicy = None):

    @mcp.tool(
        name="lakebase_create_db_role",
        annotations={
            "title": "Create Postgres Role",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_create_db_role(params: CreateDBRoleInput) -> str:
        """Create an OAuth-linked Postgres role for a Databricks identity.

        The role maps a Databricks user, service principal, or group to a
        Postgres role that logs in with the identity's OAuth token
        (LAKEBASE_OAUTH_V1). It gets LOGIN but no table privileges — grant those
        separately.

        method='api' (default) creates the role on a project branch through the
        Lakebase API; requires CAN USE or CAN MANAGE on the project.
        method='sql' runs databricks_create_role() over the server's database
        connection (needs CREATE ROLE there). Per the Data API docs, roles that
        will be granted to authenticator must be created this way.

        Service principals: pass the application (client) id, not the display name.
        Group names are case-sensitive and must match the workspace exactly.
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_create_db_role")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            if params.method == "sql":
                await pool.execute_query(
                    "CREATE EXTENSION IF NOT EXISTS databricks_auth",
                    tool_name="lakebase_create_db_role",
                )
                await pool.execute_query(
                    "SELECT databricks_create_role(%s, %s)",
                    (params.identity_name, params.identity_type),
                    tool_name="lakebase_create_db_role",
                )
                return json.dumps(
                    {
                        "status": "created",
                        "method": "sql",
                        "identity_name": params.identity_name,
                        "identity_type": params.identity_type,
                        "message": (
                            f"Postgres role created for {params.identity_type} "
                            f"'{params.identity_name}' on the server's database. The role has "
                            "LOGIN but no privileges. Use lakebase_setup_data_api_access to "
                            "grant permissions."
                        ),
                    },
                    indent=2,
                )

            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch_name)
            role_id = params.role_id or _role_id_for(params.identity_name, params.identity_type)
            role = Role(
                spec=RoleRoleSpec(
                    postgres_role=params.identity_name,
                    identity_type=RoleIdentityType[params.identity_type],
                    auth_method=RoleAuthMethod.LAKEBASE_OAUTH_V1,
                )
            )
            op = await la.run(ws.postgres.create_role, parent=branch, role=role, role_id=role_id)
            result = await la.run(_operation_result, op, params.wait_seconds)
            return json.dumps(
                {
                    "status": "created" if result["done"] else "creating",
                    "method": "api",
                    "role": f"{branch}/roles/{role_id}",
                    "postgres_role": params.identity_name,
                    "identity_type": params.identity_type,
                    "auth_method": RoleAuthMethod.LAKEBASE_OAUTH_V1.value,
                    **result,
                    "message": (
                        f"OAuth role for {params.identity_type} '{params.identity_name}' "
                        + ("created" if result["done"] else "is being created")
                        + f" on {branch}. It has LOGIN but no table privileges; grant them "
                        "with SQL (lakebase_setup_data_api_access for Data API access)."
                    ),
                },
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_setup_data_api_access",
        annotations={
            "title": "Setup Data API Access",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_setup_data_api_access(
        params: SetupDataAPIAccessInput,
    ) -> str:
        """Grant a Databricks identity the permissions needed for Data API access.

        Runs over the server's own database connection, so it applies to the
        database the server is connected to (LAKEBASE_HOST / LAKEBASE_ENDPOINT).

        The Data API requires:
        1. The identity's Postgres role is GRANTED to authenticator
        2. The role has USAGE on the target schema
        3. The role has specific table privileges (SELECT, INSERT, etc.)
        4. Optionally: USAGE on sequences (for serial columns) and EXECUTE on functions (for RPC)

        WARNING: Do not grant the project owner role to authenticator. Use a
        service principal or non-owner user. Per the Data API docs, roles
        created in the Lakebase UI cannot be granted to authenticator; create
        them with lakebase_create_db_role(method='sql').

        Steps this tool executes:
        1. GRANT "{identity}" TO authenticator
        2. GRANT USAGE ON SCHEMA "{schema}" TO "{identity}"
        3. GRANT {privileges} ON ALL TABLES IN SCHEMA "{schema}" TO "{identity}"
        4. (optional) GRANT USAGE ON ALL SEQUENCES
        5. (optional) GRANT EXECUTE ON ALL FUNCTIONS
        """
        if governance:
            allowed, error_msg = governance.check_tool_access("lakebase_setup_data_api_access")
            if not allowed:
                return f"Error: {error_msg}"
        try:
            identity = _quote_ident(params.identity_name)
            schema = _quote_ident(params.schema_name)
            privs = ", ".join(dict.fromkeys(params.privileges))
            statements = [
                f"GRANT {identity} TO authenticator",
                f"GRANT USAGE ON SCHEMA {schema} TO {identity}",
                f"GRANT {privs} ON ALL TABLES IN SCHEMA {schema} TO {identity}",
            ]
            if params.grant_sequences:
                statements.append(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {identity}")
            if params.grant_functions:
                statements.append(f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {schema} TO {identity}")

            grants_executed = []
            for statement in statements:
                await pool.execute_query(statement, tool_name="lakebase_setup_data_api_access")
                grants_executed.append(statement)

            return json.dumps(
                {
                    "status": "configured",
                    "identity": params.identity_name,
                    "schema": params.schema_name,
                    "privileges": list(dict.fromkeys(params.privileges)),
                    "grants_executed": grants_executed,
                    "message": (
                        f"Data API access configured for '{params.identity_name}' on schema "
                        f"'{params.schema_name}'. The identity can now use the REST Data API "
                        "with Databricks OAuth tokens."
                    ),
                },
                indent=2,
            )
        except Exception as e:
            if "permission denied to grant role" in str(e).lower():
                return (
                    f"Error: Cannot grant role '{params.identity_name}' to authenticator. "
                    "This happens when:\n"
                    "- The role was created in the Lakebase UI (possibly also the Lakebase API) "
                    "instead of databricks_create_role\n"
                    "- The target is the project owner role\n"
                    "Fix: create the role with lakebase_create_db_role(method='sql'), then retry."
                )
            return handle_error(e)

    @mcp.tool(
        name="lakebase_generate_credential",
        annotations={
            "title": "Generate Database Credential",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )
    async def lakebase_generate_credential(
        params: GenerateCredentialInput,
    ) -> str:
        """Generate a short-lived OAuth database credential for a Lakebase endpoint.

        Returns a temporary token (1-hour expiry) that can be used as the
        PostgreSQL password for direct wire protocol or Data API access.

        The token is scoped to the requesting Databricks identity.
        Token expiry is checked only at login; open connections stay alive.

        Use for:
        - Connecting external tools (DBeaver, pgAdmin, Postman) to Lakebase
        - Programmatic access from scripts or CI/CD
        - Testing Data API access with curl

        By default, the token is redacted for safety. Set redact=False for the full token.
        """
        try:
            ws = la.client()
            endpoint = await la.run(
                la.endpoint_name, ws, params.project_name, params.branch_name, params.endpoint_name
            )
            credential = await la.run(ws.postgres.generate_database_credential, endpoint=endpoint)
            token = credential.token or ""
            expire_time = credential.as_dict().get("expire_time", "")

            if params.redact and len(token) > 8:
                token_display = token[:4] + "..." + token[-4:]
            elif params.redact:
                token_display = "****"
            else:
                token_display = token

            output = {
                "token": token_display,
                "expire_time": expire_time,
                "endpoint": endpoint,
                "usage": (
                    "Use the token as the PostgreSQL password with your Databricks "
                    "identity (email, or the service principal's application id) as the "
                    "username, or as the Bearer token for Data API requests."
                ),
            }

            if not params.redact:
                output["warning"] = (
                    "Token is returned in PLAINTEXT. Do not log or share this output. "
                    "Token expires in ~1 hour."
                )

            return json.dumps(output, indent=2)
        except Exception as e:
            return handle_error(e)

    @mcp.tool(
        name="lakebase_list_db_roles",
        annotations={
            "title": "List Database Roles",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def lakebase_list_db_roles(params: ListDBRolesInput) -> str:
        """List the Postgres roles on a Lakebase branch.

        Shows each role's Postgres name, backing Databricks identity type, auth
        method (LAKEBASE_OAUTH_V1, PG_PASSWORD_SCRAM_SHA_256, NO_LOGIN), role
        attributes and standard memberships (e.g. DATABRICKS_SUPERUSER).
        Memberships granted with SQL (e.g. GRANT ... TO authenticator) are not
        part of this listing.

        By default excludes system roles (authenticator, anonymous, databricks_*,
        pg_*, cloud_*). Set include_system=True to see all roles.
        """
        try:
            ws = la.client()
            branch = await la.run(la.branch_name, ws, params.project_name, params.branch_name)
            roles = await la.run(lambda: list(ws.postgres.list_roles(parent=branch)))
            summaries = [_role_summary(r) for r in roles]
            if not params.include_system:
                summaries = [s for s in summaries if not _is_system_role(s["postgres_role"])]
            summaries.sort(key=lambda s: s["postgres_role"] or "")
            return json.dumps(
                {"branch": branch, "role_count": len(summaries), "roles": summaries},
                indent=2,
                default=str,
            )
        except Exception as e:
            return handle_error(e)
