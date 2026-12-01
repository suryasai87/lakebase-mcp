"""Async PostgreSQL connection pool for Lakebase with autoscaling-aware retry.

Merged: base pool + Gap 1 (scale-to-zero retry) + Gap 4 (read replica routing).
Instrumented: all queries and connections emit observability spans.
"""
import logging
import asyncio
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from server.config import config
from server.observability import record_span, OperationType

logger = logging.getLogger(__name__)


def _connection_kwargs(credentials=None):
    """psycopg connection kwargs; a coroutine when OAuth credentials are minted."""
    base = {"row_factory": dict_row, "autocommit": True}
    if credentials is None:
        return base

    async def with_credentials():
        return {**base, **await credentials.kwargs()}

    return with_credentials


class LakebasePool:
    """Manages async connection pool to Lakebase PostgreSQL.

    Designed for Lakebase Autoscaling with:
    - Exponential backoff retry for scale-to-zero wake-up
    - Connection health checks before checkout
    - Automatic reconnection on transient failures
    - Read replica routing for read-only queries
    """

    def __init__(self):
        self._primary_pool: Optional[AsyncConnectionPool] = None
        self._replica_pool: Optional[AsyncConnectionPool] = None

    async def initialize(
        self, conninfo: str, replica_conninfo: str = None,
        credentials=None, replica_credentials=None,
    ):
        """Initialize primary (and optional replica) connection pools.

        credentials / replica_credentials: optional OAuthCredentialProvider;
        each new connection then logs in with a freshly valid OAuth token.
        """
        self._primary_pool = AsyncConnectionPool(
            conninfo=conninfo,
            min_size=config.pool_min_size,
            max_size=config.pool_max_size,
            open=False,
            kwargs=_connection_kwargs(credentials),
            # Autoscaling-critical settings:
            check=AsyncConnectionPool.check_connection,
            max_lifetime=config.pool_max_lifetime,
            max_idle=config.pool_max_idle,
            reconnect_timeout=30,
        )
        await self._primary_pool.open()
        logger.info("Lakebase primary connection pool initialized (autoscaling-aware)")

        if replica_conninfo:
            self._replica_pool = AsyncConnectionPool(
                conninfo=replica_conninfo,
                min_size=1,
                max_size=config.pool_max_size,
                open=False,
                kwargs=_connection_kwargs(replica_credentials),
                check=AsyncConnectionPool.check_connection,
                max_lifetime=config.pool_max_lifetime,
                max_idle=config.pool_max_idle,
                reconnect_timeout=30,
            )
            await self._replica_pool.open()
            logger.info("Lakebase replica connection pool initialized")

    @property
    def initialized(self) -> bool:
        return self._primary_pool is not None

    async def close(self):
        if self._primary_pool:
            await self._primary_pool.close()
            self._primary_pool = None
            logger.info("Lakebase primary pool closed")
        if self._replica_pool:
            await self._replica_pool.close()
            self._replica_pool = None
            logger.info("Lakebase replica pool closed")

    async def _acquire_connection(
        self, target_pool: AsyncConnectionPool
    ) -> psycopg.AsyncConnection:
        """Acquire a connection with scale-to-zero retry logic.

        Retries only on connection-level errors (S2Z wake-up). Once a
        connection is acquired, it is returned directly — query errors
        during usage are NOT retried.
        """
        last_error = None
        for attempt in range(config.scale_to_zero_retry_attempts):
            try:
                conn = await target_pool.getconn()
                return conn
            except (
                psycopg.OperationalError,
                psycopg.errors.ConnectionException,
                ConnectionRefusedError,
                OSError,
            ) as e:
                last_error = e
                delay = min(
                    config.scale_to_zero_retry_base_delay * (2**attempt),
                    config.scale_to_zero_max_delay,
                )
                logger.warning(
                    f"Connection attempt {attempt + 1}/{config.scale_to_zero_retry_attempts} failed "
                    f"(compute may be waking from scale-to-zero). Retrying in {delay:.1f}s..."
                )
                await asyncio.sleep(delay)

        raise ConnectionError(
            f"Failed to connect after {config.scale_to_zero_retry_attempts} attempts. "
            f"Lakebase compute may still be starting. Last error: {last_error}"
        )

    @asynccontextmanager
    async def connection(
        self, prefer_replica: bool = False
    ) -> AsyncGenerator[psycopg.AsyncConnection, None]:
        """Get a connection with scale-to-zero retry logic.

        If the Lakebase compute is suspended (scale-to-zero), the first
        connection attempt will fail. This method retries with exponential
        backoff to allow the compute to wake up (~hundreds of milliseconds).

        Args:
            prefer_replica: If True and replica pool is available, use replica.
                            Falls back to primary if replica is unavailable.
        """
        target_pool = self._primary_pool
        if prefer_replica and self._replica_pool:
            target_pool = self._replica_pool

        if not target_pool:
            raise RuntimeError("Pool not initialized. Call initialize() first.")

        # Acquire connection with S2Z retry — separated from usage so that
        # query errors during yield are NOT caught by the retry loop.
        try:
            conn = await self._acquire_connection(target_pool)
        except ConnectionError:
            # If replica failed, fall back to primary before giving up
            if prefer_replica and self._replica_pool and target_pool is self._replica_pool:
                logger.warning("Replica unavailable, falling back to primary pool.")
                target_pool = self._primary_pool
                conn = await self._acquire_connection(target_pool)
            else:
                raise

        # Return the connection to the pool that issued it — returning a
        # primary connection to the replica pool raises ValueError and leaks it.
        try:
            yield conn
        finally:
            await target_pool.putconn(conn)

    async def execute_query(
        self, sql: str, params: tuple = None, max_rows: int = None,
        tool_name: str = None,
    ) -> list[dict[str, Any]]:
        """Execute a SQL query (read-write) and return results as list of dicts."""
        effective_max = max_rows or config.max_rows
        tagged_sql = f"/* lakebase_mcp:{tool_name} */ {sql}" if tool_name else sql
        t0 = time.perf_counter()
        success = True
        row_count = 0
        try:
            async with self.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(tagged_sql, params)
                    if cur.description:
                        rows = await cur.fetchmany(effective_max)
                        row_count = len(rows)
                        return [dict(row) for row in rows]
                    row_count = cur.rowcount
                    return [{"affected_rows": cur.rowcount}]
        except Exception:
            success = False
            raise
        finally:
            duration = (time.perf_counter() - t0) * 1000
            record_span(
                OperationType.SQL_QUERY,
                tool_name or "execute_query",
                duration,
                success=success,
                metadata={"row_count": row_count, "sql_prefix": sql[:80]},
            )

    async def execute_readonly(
        self, sql: str, params: tuple = None, max_rows: int = None,
        tool_name: str = None, prefer_replica: bool = True,
    ) -> list[dict]:
        """Execute query in a read-only transaction, routed to replica if available.

        Pass prefer_replica=False for per-compute statistics (pg_stat_*), which
        describe only the compute they are read from.
        """
        effective_max = max_rows or config.max_rows
        tagged_sql = f"/* lakebase_mcp:{tool_name} */ {sql}" if tool_name else sql
        t0 = time.perf_counter()
        success = True
        row_count = 0
        try:
            async with self.connection(prefer_replica=prefer_replica) as conn:
                async with conn.transaction():
                    await conn.execute("SET TRANSACTION READ ONLY")
                    async with conn.cursor() as cur:
                        # prepare=True forces the extended query protocol, so the
                        # server rejects stacked statements ("; COMMIT; ...") that
                        # would otherwise escape the READ ONLY transaction.
                        await cur.execute(tagged_sql, params, prepare=True)
                        if cur.description:
                            rows = await cur.fetchmany(effective_max)
                            row_count = len(rows)
                            return [dict(row) for row in rows]
                        return []
        except Exception:
            success = False
            raise
        finally:
            duration = (time.perf_counter() - t0) * 1000
            record_span(
                OperationType.SQL_READONLY,
                tool_name or "execute_readonly",
                duration,
                success=success,
                metadata={"row_count": row_count, "sql_prefix": sql[:80]},
            )


pool = LakebasePool()
