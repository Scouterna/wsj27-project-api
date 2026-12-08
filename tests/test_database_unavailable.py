"""A request that cannot reach Postgres, as while it restarts, gets 503 and no traceback."""

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(111, "Connection refused"),
        asyncpg.CannotConnectNowError("the database system is shutting down"),
        asyncpg.AdminShutdownError("terminating connection due to administrator command"),
        asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    ],
)
def test_database_unavailable_is_503(error):
    path = f"/test-database-unavailable/{type(error).__name__}"

    @app.get(path)
    async def fails():
        raise error

    response = TestClient(app).get(path)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.headers["Cache-Control"].startswith("no-store")


def test_other_errors_stay_500():
    @app.get("/test-database-unavailable/other")
    async def fails():
        raise ValueError("a bug")

    response = TestClient(app, raise_server_exceptions=False).get("/test-database-unavailable/other")

    assert response.status_code == 500
