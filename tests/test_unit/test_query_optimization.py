"""Unit tests for query optimization tools (slow queries, index usage, table scans)."""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from server.tools.query_optimization import (
    IndexUsageInput,
    SlowQueriesInput,
    TableStatsInput,
    register_query_optimization_tools,
)

SINCE = "2026-12-01 09:00:00+00"


def _tool(name):
    mcp = FastMCP("test")
    register_query_optimization_tools(mcp)
    return mcp._tool_manager.get_tool(name).fn


def _slow_row(query):
    return {
        "query": query, "calls": 3, "total_time_ms": 12.5, "mean_time_ms": 4.2,
        "min_time_ms": 1.0, "max_time_ms": 9.0, "rows": 3, "rows_per_call": 1.0,
        "cache_hit_pct": 99.0,
    }


def _readonly_mock(*results):
    """execute_readonly mock returning each result in turn."""
    return AsyncMock(side_effect=list(results))


class TestSlowQueries:
    async def test_invalid_sort_rejected_without_db_call(self):
        fn = _tool("lakebase_list_slow_queries")
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = AsyncMock()
            result = await fn(SlowQueriesInput(sort_by="total_exec_time; DROP TABLE t"))
        assert result.startswith("Error: Invalid sort_by")
        mock_pool.execute_readonly.assert_not_awaited()

    async def test_extension_missing(self):
        fn = _tool("lakebase_list_slow_queries")
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock([])
            result = await fn(SlowQueriesInput())
        assert "pg_stat_statements extension is not installed" in result

    async def test_hidden_query_text_hint_and_one_line_text(self):
        fn = _tool("lakebase_list_slow_queries")
        rows = [_slow_row("<insufficient privilege>"), _slow_row("SELECT *\n  FROM `t`")]
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock([{"?column?": 1}], rows, [{"counters_since": SINCE}])
            result = await fn(SlowQueriesInput())
        assert "pg_read_all_stats" in result
        assert "SELECT * FROM 't'" in result
        assert SINCE in result

    async def test_reads_from_primary(self):
        fn = _tool("lakebase_list_slow_queries")
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock(
                [{"?column?": 1}], [_slow_row("SELECT 1")], [{"counters_since": SINCE}]
            )
            await fn(SlowQueriesInput())
        for call in mock_pool.execute_readonly.await_args_list:
            assert call.kwargs.get("prefer_replica") is False


class TestIndexUsage:
    ROWS = [
        {"schema": "public", "table": "orders", "index": "orders_note_idx", "scans": 0,
         "tuples_read": 0, "size": "16 kB", "is_unique": False, "is_primary": False},
        {"schema": "public", "table": "orders", "index": "orders_pkey", "scans": 0,
         "tuples_read": 0, "size": "16 kB", "is_unique": True, "is_primary": True},
    ]

    async def test_zero_scan_indexes_carry_caveats(self):
        fn = _tool("lakebase_index_usage")
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock(self.ROWS, [{"counters_since": SINCE}])
            result = await fn(IndexUsageInput())
        assert f"1 indexes with 0 scans since {SINCE}" in result
        assert "orders_note_idx" in result
        assert "Verify before dropping" in result
        assert "read-replica scans" in result
        assert "potentially unused" not in result

    async def test_reads_from_primary(self):
        fn = _tool("lakebase_index_usage")
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock(self.ROWS, [{"counters_since": SINCE}])
            await fn(IndexUsageInput())
        for call in mock_pool.execute_readonly.await_args_list:
            assert call.kwargs.get("prefer_replica") is False


class TestTableScanStats:
    async def test_counters_window_in_json(self):
        import json

        fn = _tool("lakebase_table_scan_stats")
        row = {"schema": "public", "table": "orders", "seq_scan": 500, "seq_tup_read": 10,
               "idx_scan": 1, "idx_tup_fetch": 1, "live_rows": 5000, "dead_rows": 0,
               "idx_scan_pct": 0.2}
        with patch("server.tools.query_optimization.pool") as mock_pool:
            mock_pool.execute_readonly = _readonly_mock([row], [{"counters_since": SINCE}])
            result = json.loads(await fn(TableStatsInput(response_format="json")))
        assert result["counters_since"] == SINCE
        assert "primary" in result["scope"]
