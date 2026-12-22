from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import asyncpg
from asyncpg import Connection, Pool, Record

from .config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)


class WSJ27ProjectError(Exception):
    """Raised for expected application-level errors, e.g. database connection failure."""


pg_pool: Pool | None = None


def db_configured() -> bool:
    """Whether a database is configured at all.

    An empty POSTGRES_DSN is a deliberate "run without a database" mode: the
    app starts, and main.py leaves out the features that need one (the /cases
    and /polls routers). Everything else works unchanged.
    """
    return bool(settings.POSTGRES_DSN)


async def connect_to_db() -> Pool | None:
    global pg_pool
    if not db_configured():
        logger.warning("POSTGRES_DSN is not set - starting without a database; /cases and /polls are disabled")
        return None
    if pg_pool is None:
        # min_size=0: the pool opens no connection until a request takes one, so
        # the app starts while Postgres is still down, as after a node switch
        # that moves both. Until it is back, every request that needs it gets
        # 503 (see _connection()); main.py retries the table setup meanwhile.
        pg_pool = await asyncpg.create_pool(
            dsn=settings.POSTGRES_DSN,
            min_size=0,
            max_inactive_connection_lifetime=60,
        )
    return pg_pool


async def close_db_connection() -> None:
    global pg_pool
    if pg_pool is not None:
        logger.info("Closing connection to DB")
        await pg_pool.close()
        pg_pool = None


# What Postgres being out of reach looks like: OSError for a refused or reset
# connection and a connect that timed out; the asyncpg errors for Postgres
# shutting down, dropping the connection mid-query, or having no connection slot
# free while everyone reconnects after a restart.
_UNAVAILABLE = (
    OSError,
    asyncpg.CannotConnectNowError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    asyncpg.ConnectionDoesNotExistError,
    asyncpg.TooManyConnectionsError,
)


@asynccontextmanager
async def _connection() -> Connection:
    """Take a connection from the pool. If Postgres can't be reached, raise
    WSJ27ProjectError, which main.py answers with 503.

    That happens while Postgres restarts: the cluster has one node, so there is a
    gap before the new one accepts connections. Only SQL runs while the
    connection is held, so an OSError here is the database's. The one file
    write inside a transaction, db_insert_attachment()'s, turns its own OSError
    into a RuntimeError so it is not taken for one.

    When the connection dies inside db_transaction(), asyncpg's transaction exit
    finds it closed and raises InterfaceError ("the underlying connection is
    closed") in place of the error that closed it. Python keeps that error as
    __context__, so an InterfaceError counts only when its __context__ does.
    """
    try:
        async with pg_pool.acquire() as conn:
            yield conn
    except (*_UNAVAILABLE, asyncpg.InterfaceError) as exc:
        if not isinstance(exc, _UNAVAILABLE) and not isinstance(exc.__context__, _UNAVAILABLE):
            raise
        raise WSJ27ProjectError(f"Database unavailable: {type(exc).__name__}: {exc}") from exc


async def db_execute(query: str, *args) -> None:
    async with _connection() as conn:
        logger.debug(f"PSQL: {query}")
        await conn.execute(query, *args)


async def db_fetch(query: str, *args) -> list[Record] | None:
    async with _connection() as conn:
        logger.debug(f"PSQL: {query}")
        return await conn.fetch(query, *args)


async def db_fetchrow(query: str, *args) -> Record | None:
    async with _connection() as conn:
        logger.debug(f"PSQL: {query}")
        return await conn.fetchrow(query, *args)


@asynccontextmanager
async def db_transaction() -> Connection:
    """Yield a connection with an open transaction, for callers that need several
    statements to commit atomically."""
    async with _connection() as conn, conn.transaction():
        yield conn
