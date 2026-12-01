"""Unit tests for SQL query tools — updated for sqlglot governance."""
import pytest
from server.tools.query import ExecuteQueryInput
from server.governance.sql_guard import SQLGovernor, PROFILES
from server.utils.formatting import ResponseFormat


class TestWriteDetection:
    """Write detection now uses SQLGovernor.is_write() instead of WRITE_PATTERNS regex."""

    @pytest.fixture
    def gov(self):
        return SQLGovernor(PROFILES["admin"])

    def test_select_is_not_write(self, gov):
        assert not gov.is_write("SELECT * FROM users")

    def test_insert_is_write(self, gov):
        assert gov.is_write("INSERT INTO users VALUES (1, 'test')")

    def test_update_is_write(self, gov):
        assert gov.is_write("UPDATE users SET name = 'test'")

    def test_delete_is_write(self, gov):
        assert gov.is_write("DELETE FROM users WHERE id = 1")

    def test_drop_is_write(self, gov):
        assert gov.is_write("DROP TABLE users")

    def test_create_is_write(self, gov):
        assert gov.is_write("CREATE TABLE test (id int)")

    def test_case_insensitive(self, gov):
        assert gov.is_write("insert into users values (1)")


class TestQueryInputValidation:
    def test_valid_query(self):
        params = ExecuteQueryInput(sql="SELECT 1")
        assert params.sql == "SELECT 1"

    def test_default_max_rows(self):
        params = ExecuteQueryInput(sql="SELECT 1")
        assert params.max_rows == 100

    def test_dangerous_function_blocked(self):
        with pytest.raises(ValueError, match="blocked function"):
            ExecuteQueryInput(sql="SELECT pg_terminate_backend(123)")

    def test_empty_sql_rejected(self):
        with pytest.raises(ValueError):
            ExecuteQueryInput(sql="")

    def test_max_rows_bounds(self):
        with pytest.raises(ValueError):
            ExecuteQueryInput(sql="SELECT 1", max_rows=2000)


class TestReadPathStackedStatements:
    """read_query / explain must reject stacked or hidden writes before touching the DB."""

    PAYLOADS = [
        "SELECT 1; COMMIT; DO $$ BEGIN EXECUTE 'DROP TABLE victim'; END $$",
        "SELECT 1; COMMIT; WITH d AS (DELETE FROM victim RETURNING *) SELECT * FROM d",
        "WITH d AS (DELETE FROM victim RETURNING *) SELECT * FROM d",
        "SELECT * INTO stolen FROM victim",
        "SELECT 1; SELECT 2",
    ]

    @staticmethod
    def _tool(name, profile="read_only"):
        from mcp.server.fastmcp import FastMCP
        from server.governance.policy import GovernanceConfig, GovernancePolicy
        from server.governance.tool_guard import ToolAccessPolicy
        from server.tools.query import register_query_tools

        mcp = FastMCP("test")
        governance = GovernancePolicy(
            sql_governor=SQLGovernor(PROFILES[profile]),
            tool_policy=ToolAccessPolicy(),
            _config=GovernanceConfig(),
        )
        register_query_tools(mcp, governance)
        return mcp._tool_manager.get_tool(name).fn

    @pytest.mark.parametrize("sql", PAYLOADS)
    async def test_read_query_rejects(self, sql):
        from unittest.mock import AsyncMock, patch
        from server.tools.query import ExecuteQueryInput

        fn = self._tool("lakebase_read_query")
        with patch("server.tools.query.pool") as mock_pool:
            mock_pool.execute_readonly = AsyncMock()
            result = await fn(ExecuteQueryInput(sql=sql))
        assert result.startswith("Error:")
        mock_pool.execute_readonly.assert_not_awaited()

    @pytest.mark.parametrize("sql", PAYLOADS)
    async def test_explain_rejects(self, sql):
        from unittest.mock import AsyncMock, patch
        from server.tools.query import ExplainQueryInput

        fn = self._tool("lakebase_explain_query")
        with patch("server.tools.query.pool") as mock_pool:
            mock_pool.execute_readonly = AsyncMock()
            result = await fn(ExplainQueryInput(sql=sql, analyze=True))
        assert result.startswith("Error:")
        mock_pool.execute_readonly.assert_not_awaited()

    async def test_read_query_allows_single_select(self):
        from unittest.mock import AsyncMock, patch
        from server.tools.query import ExecuteQueryInput

        fn = self._tool("lakebase_read_query")
        with patch("server.tools.query.pool") as mock_pool:
            mock_pool.execute_readonly = AsyncMock(return_value=[{"one": 1}])
            result = await fn(ExecuteQueryInput(sql="SELECT 1 AS one"))
        assert not result.startswith("Error:")
        mock_pool.execute_readonly.assert_awaited_once()
