"""A traceback in the log means a bug, and nothing else.

The cluster alerts when a container keeps logging Python tracebacks. So the
scheduled Scoutnet refresh logs an unexpected error with its traceback, and
Scoutnet being unreachable - which happens and fixes itself - without one.
On 2026-12-14 a decoder bug failed every refresh for a day behind a one-line
"Cache refresh failed" that nobody saw.
"""

import asyncio
import logging

import pytest

from app import scoutnet


@pytest.fixture(autouse=True)
def _live_scoutnet_settings(monkeypatch):
    """As deployed, whatever a local src/.env says: an interval of 0 never schedules a refresh."""
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_REFRESH_INTERVAL_HOURS", 1)
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_DEV_CACHE", False)
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_SNAPSHOT_DIR", None)


class _Stop(Exception):
    """Ends the otherwise endless refresh loop once the retry has run."""


def _run_refresh_loop(monkeypatch, first_error: Exception) -> None:
    """One scheduled refresh that fails with first_error, then succeeds on the retry."""
    outcomes = [first_error, None]
    sleeps = []

    async def _fake_update():
        if error := outcomes.pop(0):
            raise error

    async def _fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:  # until the refresh, the retry delay, until the next refresh
            raise _Stop

    monkeypatch.setattr(scoutnet, "_update_project_cache", _fake_update)
    monkeypatch.setattr(scoutnet.asyncio, "sleep", _fake_sleep)
    with pytest.raises(_Stop):
        asyncio.run(scoutnet._scheduled_cache_refresh())
    assert outcomes == []  # the retry ran


def _refresh_failures(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("Cache refresh failed")]


def test_an_unexpected_refresh_error_is_logged_with_its_traceback(monkeypatch, caplog):
    _run_refresh_loop(monkeypatch, KeyError("choices"))
    [record] = _refresh_failures(caplog)
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None


def test_scoutnet_unavailable_is_a_warning_without_traceback(monkeypatch, caplog):
    _run_refresh_loop(monkeypatch, scoutnet.ScoutnetRequestError("Scoutnet request failed"))
    [record] = _refresh_failures(caplog)
    assert record.levelno == logging.WARNING
    assert record.exc_info is None


def test_only_scoutnet_failures_become_scoutnet_request_errors(monkeypatch):
    """A bug inside the fetch must reach the traceback handlers, not pass as Scoutnet being down."""

    def _client(handler):
        transport = scoutnet.httpx.MockTransport(handler)
        return lambda **kwargs: _RealClient(transport=transport, **kwargs)

    _RealClient = scoutnet.httpx.AsyncClient
    for handler in (
        lambda request: scoutnet.httpx.Response(503),
        lambda request: scoutnet.httpx.Response(200, text="<html>not json</html>"),
    ):
        monkeypatch.setattr(scoutnet.httpx, "AsyncClient", _client(handler))
        with pytest.raises(scoutnet.ScoutnetRequestError):
            asyncio.run(scoutnet._scoutnet_get("https://scoutnet.example/api?key=secret"))
    with pytest.raises(scoutnet.ScoutnetRequestError):  # httpx.InvalidURL, for a form URL Scoutnet sent
        asyncio.run(scoutnet._scoutnet_get("https://scoutnet.example/api\x00"))

    def _bug(request):
        raise KeyError("a bug")  # Not RuntimeError: ScoutnetRequestError is one

    monkeypatch.setattr(scoutnet.httpx, "AsyncClient", _client(_bug))
    with pytest.raises(KeyError):
        asyncio.run(scoutnet._scoutnet_get("https://scoutnet.example/api?key=secret"))
