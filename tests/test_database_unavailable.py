"""A request that cannot reach Postgres, as while it restarts, gets 503 and no traceback.

The pool is faked: it fails either when a connection is taken or in the middle of
a query, the two ways a restart shows up. Requests go through the real app and the
real db_* functions, so this also checks what db.py translates and that main.py
answers it.
"""

from contextlib import asynccontextmanager

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app

UNAVAILABLE = [
    ConnectionRefusedError(111, "Connection refused"),
    TimeoutError(),
    asyncpg.CannotConnectNowError("the database system is shutting down"),
    asyncpg.AdminShutdownError("terminating connection due to administrator command"),
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
]


class FailingPool:
    """Raises error when a connection is taken, or from the query if mid_query."""

    def __init__(self, error, mid_query=False):
        self.error, self.mid_query = error, mid_query

    @asynccontextmanager
    async def acquire(self):
        if not self.mid_query:
            raise self.error
        yield self

    async def fetch(self, *args):
        raise self.error

    @asynccontextmanager
    async def transaction(self):
        yield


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


def test_other_database_errors_stay_500(monkeypatch):
    monkeypatch.setattr(db, "pg_pool", FailingPool(asyncpg.UndefinedTableError("no such table"), mid_query=True))

    response = TestClient(app, raise_server_exceptions=False).get("/test-database-unavailable/fetch")

    assert response.status_code == 500
