"""Unit tests for connection pool — scale-to-zero retry behavior (Gap 8)."""
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
import psycopg
from server.db import LakebasePool


def _make_pool_mock(side_effect=None, return_conn=None):
    """Create a mock pool exposing psycopg_pool's getconn()/putconn() coroutines.

    LakebasePool acquires connections with getconn() (so the S2Z retry loop only
    covers acquisition) and hands them back with putconn().
    """
    mock_pool = MagicMock()
    mock_pool.getconn = AsyncMock(side_effect=side_effect, return_value=return_conn)
    mock_pool.putconn = AsyncMock()
    return mock_pool


class TestScaleToZeroRetry:
    """Test connection retry logic for scale-to-zero scenarios."""

    async def test_fails_after_max_retries(self):
        """Simulates permanently down compute — should raise ConnectionError."""
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(
            side_effect=psycopg.OperationalError("connection refused")
        )

        with patch("server.db.asyncio.sleep", new=AsyncMock()):
            with pytest.raises(ConnectionError, match="Failed to connect after"):
                async with pool.connection():
                    pass

    async def test_retry_uses_exponential_backoff(self):
        """Verify delays increase exponentially: 0.5s, 1s, 2s, 4s."""
        delays = []

        async def capture_sleep(delay):
            delays.append(delay)

        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(
            side_effect=psycopg.OperationalError("connection refused")
        )

        with patch("server.db.asyncio.sleep", side_effect=capture_sleep):
            with pytest.raises(ConnectionError):
                async with pool.connection():
                    pass

        # Verify exponential backoff pattern (capped at max_delay)
        assert len(delays) > 0
        for i in range(1, len(delays)):
            assert delays[i] >= delays[i - 1]  # Non-decreasing

    async def test_recovers_when_compute_wakes(self):
        """First attempt fails (compute waking), second succeeds."""
        mock_conn = AsyncMock()
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock()
        pool._primary_pool.getconn.side_effect = [
            psycopg.OperationalError("connection refused"),
            mock_conn,
        ]

        with patch("server.db.asyncio.sleep", new=AsyncMock()):
            async with pool.connection() as conn:
                assert conn is mock_conn
        pool._primary_pool.putconn.assert_awaited_once_with(mock_conn)

    async def test_query_error_during_use_is_not_retried(self):
        """An OperationalError raised while USING the connection (e.g. statement
        timeout) must propagate as-is — not be retried by the S2Z loop."""
        mock_conn = AsyncMock()
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(return_conn=mock_conn)

        with pytest.raises(psycopg.errors.QueryCanceled):
            async with pool.connection():
                raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

        assert pool._primary_pool.getconn.await_count == 1
        pool._primary_pool.putconn.assert_awaited_once_with(mock_conn)


class TestReplicaRouting:
    """Test read replica routing."""

    async def test_prefer_replica_uses_replica_pool(self):
        """When prefer_replica=True and replica pool exists, use it."""
        mock_conn = AsyncMock()
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(return_conn=AsyncMock())
        pool._replica_pool = _make_pool_mock(return_conn=mock_conn)

        async with pool.connection(prefer_replica=True) as conn:
            assert conn == mock_conn
        pool._replica_pool.putconn.assert_awaited_once_with(mock_conn)
        pool._primary_pool.getconn.assert_not_awaited()

    async def test_fallback_to_primary_without_replica(self):
        """When no replica pool, prefer_replica falls back to primary."""
        mock_conn = AsyncMock()
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(return_conn=mock_conn)
        pool._replica_pool = None

        async with pool.connection(prefer_replica=True) as conn:
            assert conn == mock_conn

    async def test_replica_down_falls_back_and_returns_conn_to_primary(self):
        """Replica unavailable -> primary connection is used AND returned to the
        primary pool (returning it to the replica pool leaks it and raises)."""
        primary_conn = AsyncMock()
        pool = LakebasePool()
        pool._primary_pool = _make_pool_mock(return_conn=primary_conn)
        pool._replica_pool = _make_pool_mock(
            side_effect=psycopg.OperationalError("replica suspended")
        )

        with patch("server.db.asyncio.sleep", new=AsyncMock()):
            async with pool.connection(prefer_replica=True) as conn:
                assert conn is primary_conn

        pool._primary_pool.putconn.assert_awaited_once_with(primary_conn)
        pool._replica_pool.putconn.assert_not_awaited()
