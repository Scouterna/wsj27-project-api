"""No Scoutnet API key in a log line, an error message or a traceback.

On 2026-12-29 a DNS failure put a question key in the pod log: the form URLs
Scoutnet sends carry it as https://<project id>:<key>@www.scoutnet.se/..., and
only the query was stripped before logging.
"""

import asyncio
import logging
import traceback

import httpx
import pytest
from pydantic import ValidationError

from app import scoutnet
from app.config import ProjectConfig, Settings

KEY = "5ec2e7a91bd04f63"
USERINFO_URL = f"https://4711:{KEY}@www.scoutnet.se/api/project/get/questions?form_id=1"
QUERY_URL = f"https://www.scoutnet.se/api/project/get/questions?id=4711&key={KEY}"
LOGGED_URL = "https://www.scoutnet.se/api/project/get/questions"

_RealClient = httpx.AsyncClient


def _dns_failure(request):
    raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")


def _timeout(request):
    raise httpx.ReadTimeout("")


@pytest.fixture(autouse=True)
def _settings(monkeypatch, caplog):
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_DEV_CACHE", False)
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_SNAPSHOT_DIR", None)
    caplog.set_level(logging.DEBUG, logger="app")


def _answer_with(monkeypatch, handler):
    monkeypatch.setattr(
        scoutnet.httpx,
        "AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.parametrize("url", [USERINFO_URL, QUERY_URL])
@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (_dns_failure, "ConnectError: [Errno -3] Temporary failure in name resolution"),
        (_timeout, "ReadTimeout"),
        (lambda request: httpx.Response(403), "HTTP 403"),
        (lambda request: httpx.Response(302, headers={"location": str(request.url)}), "HTTP 302"),
        (lambda request: httpx.Response(200, text="<html>"), "JSONDecodeError"),
    ],
)
def test_a_failed_fetch_names_the_url_and_reason_but_not_the_key(monkeypatch, caplog, url, handler, reason):
    _answer_with(monkeypatch, handler)
    with pytest.raises(scoutnet.ScoutnetRequestError) as raised:
        asyncio.run(scoutnet._scoutnet_get(url))
    [record] = [r for r in caplog.records if r.name == "app.scoutnet"]
    assert LOGGED_URL in record.getMessage() and reason in record.getMessage()
    assert LOGGED_URL in str(raised.value)
    # The traceback too: asyncio logs it for a parallel fetch nobody awaited.
    assert KEY not in caplog.text + "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (f"https://www.scoutnet.se:{KEY}/api", "InvalidURL"),  # The key is read as a port here
        (f"4711:{KEY}@www.scoutnet.se/api", "UnsupportedProtocol"),  # And as part of the path here
    ],
)
def test_an_invalid_url_is_not_logged_at_all(caplog, url, reason):
    with pytest.raises(scoutnet.ScoutnetRequestError) as raised:
        asyncio.run(scoutnet._scoutnet_get(url))
    assert f"<invalid URL>: {reason}" in caplog.text
    assert KEY not in caplog.text + "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize("url", [USERINFO_URL, QUERY_URL])
def test_the_dev_cache_and_snapshot_logs_leave_the_key_out(monkeypatch, caplog, tmp_path, url):
    _answer_with(monkeypatch, lambda request: httpx.Response(200, json={}))
    monkeypatch.setattr(scoutnet, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_DEV_CACHE", True)
    asyncio.run(scoutnet._scoutnet_get(url))  # Fetched and cached
    asyncio.run(scoutnet._scoutnet_get(url))  # Served from the cache
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_SNAPSHOT_DIR", tmp_path / "empty")
    with pytest.raises(scoutnet.ScoutnetRequestError):
        asyncio.run(scoutnet._scoutnet_get(url))
    assert [r.getMessage().split(" http")[0] for r in caplog.records if LOGGED_URL in r.getMessage()] == [
        "Cached response for",
        "Using cached response for",
        "No usable snapshot for",
    ]
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    "handler",
    [
        _dns_failure,
        lambda request: httpx.Response(404, text=f"Not found: {request.url}"),
        # Cut at 200 characters, in the middle of the key
        lambda request: httpx.Response(404, text="x" * 190 + KEY),
        lambda request: httpx.Response(403, json={"error": f"Bad key {KEY}"}),
        lambda request: httpx.Response(400, json={"message": "No", "errors": {"1": {"2": str(request.url)}}}),
    ],
)
def test_a_failed_write_leaves_the_key_out(monkeypatch, caplog, handler):
    project = ProjectConfig(id=4711, name="WSJ27", member_key="m", question_key="q", update_key=KEY)
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_OVERLAY", False)
    monkeypatch.setattr(scoutnet.settings, "SCOUTNET_PROJECTS", [project])
    monkeypatch.setattr(
        scoutnet._project_cache, "projects", {4711: scoutnet.CachedProject(project_id=4711, project_name="WSJ27")}
    )
    _answer_with(monkeypatch, handler)
    with pytest.raises(scoutnet.ScoutnetRequestError) as raised:
        asyncio.run(scoutnet.set_answer(1, "2", "value"))
    text = caplog.text + "".join(traceback.format_exception(raised.value))
    assert KEY not in text and KEY[:8] not in text


def test_a_configuration_error_leaves_the_keys_out(monkeypatch):
    """start.py logs it. Here question_key is missing, so pydantic rejects the whole project."""
    monkeypatch.setenv("SCOUTNET_PROJECTS", f'[{{"id": 4711, "name": "WSJ27", "member_key": "{KEY}"}}]')
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    assert "question_key" in str(raised.value)
    assert KEY not in str(raised.value)
