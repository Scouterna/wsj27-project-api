"""Recording when each member last used the app (#48).

`record_last_seen` runs on every authenticated request, so what matters is what
it declines to do: write more than every 15 minutes, count a service account,
or count an impersonated session as the member's own use. The write itself is
stubbed out to record the call, and the clock is ours.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app import active_users
from app import authenctication as auth


@pytest.fixture
def writes(monkeypatch):
    """Record the member numbers written, instead of writing. `.now` is the clock."""
    state = SimpleNamespace(members=[], now=10_000.0, fail=False)

    async def _fake_upsert(member_no):
        if state.fail:
            raise ConnectionError("Postgres is down")
        state.members.append(member_no)

    monkeypatch.setattr(active_users, "db_upsert_last_seen", _fake_upsert)
    monkeypatch.setattr(active_users, "_last_written", {})
    monkeypatch.setattr(active_users, "time", SimpleNamespace(monotonic=lambda: state.now, time=lambda: state.now))
    return state


def _seen(member_no: str) -> None:
    """One request by `member_no`, waiting for the background write it starts."""

    async def run():
        active_users.record_last_seen(member_no)
        if active_users._last_seen_tasks:
            await asyncio.gather(*list(active_users._last_seen_tasks), return_exceptions=True)

    asyncio.run(run())


def test_the_first_request_is_recorded(writes):
    _seen("3073781")
    assert writes.members == [3073781]


def test_requests_within_15_minutes_are_not_written_again(writes):
    _seen("3073781")
    writes.now += 14 * 60
    _seen("3073781")
    writes.now += 2 * 60  # 16 minutes after the first write
    _seen("3073781")
    assert writes.members == [3073781, 3073781]


def test_each_member_is_throttled_on_their_own(writes):
    _seen("3073781")
    _seen("1000018")
    assert writes.members == [3073781, 1000018]


@pytest.mark.parametrize("member_no", ["", "service-account-bulkread"], ids=["no-member-no", "not-a-number"])
def test_a_caller_without_a_member_number_is_never_recorded(writes, member_no):
    """Service accounts carry no member_no at all."""
    _seen(member_no)
    assert writes.members == []


def test_a_failed_write_is_logged_and_tried_again_on_the_next_request(writes, caplog):
    writes.fail = True
    with caplog.at_level(logging.WARNING):
        _seen("3073781")  # Must not raise.
    assert "Failed to record last seen" in caplog.text

    writes.fail = False
    _seen("3073781")
    assert writes.members == [3073781]


# --- Which requests count, decided in require_auth_user ---------------------


@pytest.fixture
def recorded(monkeypatch):
    """Run require_auth_user on given claims, recording what it hands to record_last_seen."""
    members = []

    async def _no_track(user_id):
        pass

    monkeypatch.setattr(auth, "track_user", _no_track)
    monkeypatch.setattr(auth, "_store_token_values", lambda user: None)
    monkeypatch.setattr(auth, "record_last_seen", members.append)
    return members


def _authenticate(monkeypatch, **claims) -> None:
    async def _fake_decode(token, request):
        return {"realm_access": {"roles": ["wsj27:cmt"]}, **claims}

    monkeypatch.setattr(auth, "decode_access_token", _fake_decode)
    request = SimpleNamespace(cookies={"wsj27-auth_access-token": "token"}, headers={})
    asyncio.run(auth.require_auth_user(request))


def test_a_members_own_session_counts(monkeypatch, recorded):
    _authenticate(monkeypatch, sub="f81d4fae-7dec", member_no="3073781")
    assert recorded == ["3073781"]


def test_an_impersonated_session_does_not_count(monkeypatch, recorded):
    """auth-api's impersonated tokens carry the target's member_no and a synthetic sub."""
    _authenticate(monkeypatch, sub="impersonated:3073781", member_no="3073781")
    assert recorded == []
