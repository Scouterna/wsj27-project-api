"""A request that cannot reach Postgres, as while it restarts, gets 503 and no traceback,
and the app starts while Postgres is down.

The pool is faked: it fails either when a connection is taken or in the middle of
a query, the two ways a restart shows up. A failure mid-query also closes the
connection, so the fake transaction then does what asyncpg's does: its exit finds
the connection closed and raises InterfaceError in place of the original error. Requests go through the real app and the
real db_* functions, so this also checks what db.py translates and that main.py
answers it.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app import db, main
from app.main import app

UNAVAILABLE = [
    ConnectionRefusedError(111, "Connection refused"),
    TimeoutError(),
    asyncpg.CannotConnectNowError("the database system is shutting down"),
    asyncpg.AdminShutdownError("terminating connection due to administrator command"),
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    asyncpg.TooManyConnectionsError("sorry, too many clients already"),
]


class FailingPool:
    """Raises ``error`` when a connection is taken, or from the query if ``mid_query``.

    ``closes``: the query's failure closed the connection, as losing Postgres does.
    """

    def __init__(self, error, mid_query=False, closes=True):
        self.error, self.mid_query, self.closes = error, mid_query, closes

    @asynccontextmanager
    async def acquire(self):
        if not self.mid_query:
            raise self.error
        yield self

    async def fetch(self, *args):
        raise self.error

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        except Exception:
            if self.closes:
                raise asyncpg.InterfaceError("cannot call Transaction.__aexit__(): the underlying connection is closed")
            raise


@app.get("/test-database-unavailable/fetch")
async def fetch():
    return await db.db_fetch("SELECT 1")


@app.get("/test-database-unavailable/transaction")
async def transaction():
    async with db.db_transaction() as conn:
        return await conn.fetch("SELECT 1")


@app.get("/test-database-unavailable/other")
async def other():
    raise ConnectionResetError(104, "Connection reset by peer")


@pytest.mark.parametrize("path", ["fetch", "transaction"])
@pytest.mark.parametrize("mid_query", [False, True], ids=["on-connect", "mid-query"])
@pytest.mark.parametrize("error", UNAVAILABLE, ids=lambda e: type(e).__name__)
def test_database_unavailable_is_503(monkeypatch, error, mid_query, path):
    monkeypatch.setattr(db, "pg_pool", FailingPool(error, mid_query))

    response = TestClient(app).get(f"/test-database-unavailable/{path}")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.headers["Cache-Control"].startswith("no-store")


def test_connection_error_outside_the_database_stays_500():
    response = TestClient(app, raise_server_exceptions=False).get("/test-database-unavailable/other")

    assert response.status_code == 500


@pytest.mark.parametrize("path", ["fetch", "transaction"])
@pytest.mark.parametrize(
    "error",
    [
        asyncpg.UndefinedTableError("no such table"),
        asyncpg.InterfaceError("cannot call Connection.fetch(): the underlying connection has been released"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_other_database_errors_stay_500(monkeypatch, error, path):
    monkeypatch.setattr(db, "pg_pool", FailingPool(error, mid_query=True, closes=False))

    response = TestClient(app, raise_server_exceptions=False).get(f"/test-database-unavailable/{path}")

    assert response.status_code == 500


# --- Postgres down when the app starts ---


def test_the_pool_is_made_without_postgres_and_a_request_then_gets_503(monkeypatch):
    """Nothing listens on port 1: connect_to_db() must not connect, and a request must not crash."""
    monkeypatch.setattr(db.settings, "POSTGRES_DSN", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setattr(db, "pg_pool", None)

    async def start_then_query():
        await db.connect_to_db()
        try:
            await db.db_fetch("SELECT 1")
        finally:
            await db.close_db_connection()

    with pytest.raises(db.WSJ27ProjectError, match="Database unavailable"):
        asyncio.run(start_then_query())


@pytest.fixture
def setup_steps(monkeypatch):
    """main.set_up_database() with its steps faked: init_tables fails as `fails` says, then succeeds."""
    steps = SimpleNamespace(fails=[], calls=[], flush_started=False)

    async def init_tables():
        steps.calls.append("init_tables")
        if steps.fails:
            raise steps.fails.pop(0)

    async def init_last_seen_table():
        steps.calls.append("init_last_seen_table")

    async def start_flush():
        steps.flush_started = True

    async def init_polls():
        steps.calls.append("poll_init")

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(main, "db_init_tables", init_tables)
    monkeypatch.setattr(main, "db_init_last_seen_table", init_last_seen_table)
    monkeypatch.setattr(main, "start_last_seen_flush", start_flush)
    monkeypatch.setattr(main, "poll_init", init_polls)
    monkeypatch.setattr(main.asyncio, "sleep", no_wait)
    return steps


def test_setup_waits_for_postgres_and_warns_once(setup_steps, caplog):
    unavailable = db.WSJ27ProjectError("Database unavailable: ConnectionRefusedError")
    setup_steps.fails = [unavailable, unavailable, unavailable]

    with caplog.at_level(logging.INFO, logger="app.main"):
        asyncio.run(main.set_up_database())

    assert setup_steps.calls.count("init_tables") == 4
    assert setup_steps.flush_started
    assert [r.levelname for r in caplog.records] == ["WARNING", "INFO"]


def test_setup_stops_on_any_other_error_with_a_traceback(setup_steps, caplog):
    setup_steps.fails = [asyncpg.InsufficientPrivilegeError("permission denied for schema public")]

    asyncio.run(main.set_up_database())

    assert setup_steps.calls == ["init_tables"]
    assert not setup_steps.flush_started
    assert caplog.records[-1].levelname == "ERROR" and caplog.records[-1].exc_info


def test_the_app_serves_while_the_database_setup_still_waits(monkeypatch):
    """The setup runs beside the app: a lifespan that awaited it would serve only after it ended."""
    setup = SimpleNamespace(finished=False, cancelled=False)

    async def slow_setup():
        try:
            await asyncio.sleep(5)
            setup.finished = True
        except asyncio.CancelledError:
            setup.cancelled = True
            raise

    async def nothing():
        pass

    monkeypatch.setattr(main, "connect_to_db", nothing)
    monkeypatch.setattr(main, "close_db_connection", nothing)
    monkeypatch.setattr(main, "scoutnet_init", nothing)
    monkeypatch.setattr(main, "scoutnet_shutdown", nothing)
    monkeypatch.setattr(main, "poll_shutdown", nothing)
    monkeypatch.setattr(main, "set_up_database", slow_setup)

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert not setup.finished

    assert setup.cancelled  # Shutdown stops a setup still waiting.
