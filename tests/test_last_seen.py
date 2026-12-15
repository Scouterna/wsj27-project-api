"""Recording when each member last used the app (#48).

`record_last_seen` runs on every authenticated request and only moves the time
in memory; `flush_last_seen` writes the times that moved and reads the table
back. What matters is that each moved time is written once, that a failed
write loses nothing, that what another replica wrote is picked up but never
moves a time backwards, that shutdown writes what is left, and that service
accounts and impersonated sessions never count. Postgres is stubbed out and the
clock is ours.
"""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app import active_users
from app import authenctication as auth
from app.db import WSJ27ProjectError


@pytest.fixture
def db(monkeypatch):
    """A fake member_last_seen table, recording each write. `.now` is the clock."""
    state = SimpleNamespace(table={}, writes=[], now=10_000.0, fail=False)

    async def _fake_upsert(seen):
        if state.fail:
            raise WSJ27ProjectError("Database unavailable: ConnectionRefusedError")  # As db.py raises it
        state.writes.append(dict(seen))
        for member, at in seen.items():
            state.table[member] = max(at, state.table.get(member, 0))

    async def _fake_list():
        if state.fail:
            raise WSJ27ProjectError("Database unavailable: ConnectionRefusedError")
        return dict(state.table)

    monkeypatch.setattr(active_users, "db_upsert_last_seen", _fake_upsert)
    monkeypatch.setattr(active_users, "db_list_last_seen", _fake_list)
    monkeypatch.setattr(active_users, "_seen_at", {})
    monkeypatch.setattr(active_users, "_unwritten", set())
    monkeypatch.setattr(active_users, "time", SimpleNamespace(time=lambda: state.now))
    return state


def _flush() -> None:
    asyncio.run(active_users.flush_last_seen())


def test_a_request_is_seen_at_once_and_written_on_the_next_flush(db):
    active_users.record_last_seen("3073781")
    db.now += 30
    active_users.record_last_seen("3073781")
    assert active_users.last_seen(3073781) == datetime.fromtimestamp(10_030.0, UTC)
    assert db.writes == []  # A request never writes by itself.

    _flush()
    assert db.writes == [{3073781: 10_030.0}]


def test_a_member_never_seen_has_no_time(db):
    assert active_users.last_seen(3073781) is None


def test_all_members_seen_go_in_one_write(db):
    active_users.record_last_seen("3073781")
    active_users.record_last_seen("1000018")
    _flush()
    assert db.writes == [{3073781: 10_000.0, 1000018: 10_000.0}]


def test_a_flush_with_nothing_new_writes_nothing(db):
    active_users.record_last_seen("3073781")
    _flush()
    _flush()
    assert len(db.writes) == 1


@pytest.mark.parametrize("member_no", ["", "service-account-bulkread"], ids=["no-member-no", "not-a-number"])
def test_a_caller_without_a_member_number_is_never_recorded(db, member_no):
    """Service accounts carry no member_no at all."""
    active_users.record_last_seen(member_no)
    _flush()
    assert db.writes == []
    assert active_users._seen_at == {}


def test_a_flush_picks_up_newer_times_from_the_table_but_never_moves_one_back(db):
    """Startup loads the table this way, and another replica's writes arrive this way."""
    db.table = {1000018: 9_000.0, 3073781: 20_000.0}
    active_users.record_last_seen("1000018")  # 10_000, newer than the table's.
    _flush()
    assert active_users.last_seen(1000018) == datetime.fromtimestamp(10_000.0, UTC)
    assert active_users.last_seen(3073781) == datetime.fromtimestamp(20_000.0, UTC)


def test_a_failed_flush_is_logged_and_written_by_the_next_one(db, caplog):
    active_users.record_last_seen("3073781")
    db.fail = True
    with caplog.at_level(logging.WARNING):
        _flush()  # Must not raise.
    [record] = [r for r in caplog.records if r.getMessage().startswith("Failed to write or read last seen times")]
    # The database being away is expected: a warning, and no traceback for the log alert.
    assert (record.levelno, record.exc_info) == (logging.WARNING, None)
    assert active_users.last_seen(3073781) is not None  # Still shown meanwhile.

    db.fail = False
    _flush()
    assert db.writes == [{3073781: 10_000.0}]


def test_startup_loads_the_table_and_shutdown_writes_what_is_left(db):
    db.table = {1000018: 9_000.0}

    async def run():
        await active_users.start_last_seen_flush()
        assert active_users.last_seen(1000018) == datetime.fromtimestamp(9_000.0, UTC)
        active_users.record_last_seen("3073781")
        await active_users.shutdown()

    asyncio.run(run())
    assert db.writes == [{3073781: 10_000.0}]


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
