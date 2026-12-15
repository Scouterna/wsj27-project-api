"""Track recently-authenticated users in memory and expose the count as a Prometheus gauge.

A user is "active" (logged in) if their token was validated within a sliding
window (``ACTIVE_USER_TIMEOUT_SECONDS``, default 10 minutes). We keep an in-memory
table of ``user_id -> last_seen`` timestamps, refreshed on every authentication,
and a single async timer sweeps out expired entries. The gauge always reflects
``len(_last_seen)``.

This is intentionally in-memory (per-pod, no persistence) — it's a real-time
operational metric, not an audit log.

The second half of the module is the durable counterpart (#48): each member's
"last seen" time, kept in Postgres so CMT can see who has never used the app or
stopped using it. See "Last seen" below.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime

import asyncpg
from prometheus_client import Gauge

from .config import get_settings
from .db import db_configured, db_execute, db_fetch

logger = logging.getLogger(__name__)

# user_id -> wall-clock time of last authentication (time.time()).
_last_seen: dict[str, float] = {}
# Guards _last_seen and _sweep_task. Both auth dependencies are async and run on
# the event loop, so an asyncio lock is sufficient (no threading involved).
_lock = asyncio.Lock()
# The single pending sweep timer, or None when the table is empty.
_sweep_task: asyncio.Task | None = None

ACTIVE_USERS = Gauge(
    "wsj27_project_active_users",
    "Number of users seen within the active-user timeout window",
)


def _timeout() -> int:
    return get_settings().ACTIVE_USER_TIMEOUT_SECONDS


def _arm_sweep(delay: float) -> None:
    """Schedule the sweep to run in ``delay`` seconds. Must hold ``_lock``."""
    global _sweep_task
    _sweep_task = asyncio.create_task(_sweep_after(max(delay, 0)))


async def _sweep_after(delay: float) -> None:
    """Wait ``delay`` seconds, then remove expired entries and re-arm as needed."""
    global _sweep_task
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return

    async with _lock:
        timeout = _timeout()
        now = time.time()
        expired = [uid for uid, seen in _last_seen.items() if seen + timeout <= now]
        for uid in expired:
            del _last_seen[uid]
        ACTIVE_USERS.set(len(_last_seen))

        if not _last_seen:
            # No running timer when the table is empty (per requirement).
            _sweep_task = None
            return

        oldest = min(_last_seen.values())
        _arm_sweep((oldest + timeout) - now)


async def track_user(user_id: str) -> None:
    """Record that ``user_id`` just authenticated; update the gauge and timer."""
    async with _lock:
        was_empty = not _last_seen
        _last_seen[user_id] = time.time()
        ACTIVE_USERS.set(len(_last_seen))
        # Only arm on the empty -> non-empty transition. If a timer is already
        # pending it re-arms itself on its next sweep; refreshing an existing
        # entry (even the oldest) at worst causes one harmless early no-op sweep.
        if was_empty:
            _arm_sweep(_timeout())


async def shutdown() -> None:
    """Cancel the pending sweep timer and write the last-seen times not yet written, on application shutdown."""
    global _sweep_task, _flusher
    async with _lock:
        if _sweep_task is not None:
            _sweep_task.cancel()
            _sweep_task = None
    if _flusher is not None:
        _stop_flushing.set()
        await _flusher
        _flusher = None


# --- Last seen (#48) ---
#
# Every authenticated request by a member counts as use. The times live in
# memory, which is what participants.py reads, and Postgres keeps them across
# restarts: startup loads the table, a request only moves the member's time in
# memory, and every 5 minutes the times that moved are written in one
# statement. Shutdown writes what is left, so only a crash loses anything, and
# at most 5 minutes of it.
#
# Each flush also reads the whole table back and keeps the later time per
# member. That picks up what another replica wrote: during a rolling update the
# old pod writes its last times only after the new one has loaded the table.
# GREATEST does the same on the Postgres side, whichever replica writes last.
#
# Service accounts carry no member number and impersonated sessions are skipped
# by the caller (require_auth_user), so neither ever creates or moves a time.

# member_no -> time.time() of their latest request, as far as this replica knows.
_seen_at: dict[int, float] = {}
# Members whose time moved since the last flush.
_unwritten: set[int] = set()
# The flush loop, and the event that tells it to flush one last time and stop.
_flusher: asyncio.Task | None = None
_stop_flushing: asyncio.Event | None = None


async def db_init_last_seen_table() -> None:
    await db_execute("""
        CREATE TABLE IF NOT EXISTS member_last_seen (
            member_no  BIGINT       PRIMARY KEY,
            last_seen  TIMESTAMPTZ  NOT NULL
        )
    """)


async def db_upsert_last_seen(seen: dict[int, float]) -> None:
    await db_execute(
        """
        INSERT INTO member_last_seen (member_no, last_seen)
        SELECT member_no, to_timestamp(seen) FROM unnest($1::bigint[], $2::float8[]) AS u(member_no, seen)
        ON CONFLICT (member_no) DO UPDATE SET last_seen = GREATEST(member_last_seen.last_seen, EXCLUDED.last_seen)
        """,
        list(seen),
        list(seen.values()),
    )


async def db_list_last_seen() -> dict[int, float]:
    rows = await db_fetch("SELECT member_no, extract(epoch FROM last_seen)::float8 AS seen FROM member_last_seen")
    return {row["member_no"]: row["seen"] for row in rows or []}


def record_last_seen(member_no: str) -> None:
    """Note that this member just used the app. The next flush writes it."""
    if not db_configured() or not member_no.isdigit():
        return
    member = int(member_no)
    _seen_at[member] = time.time()
    _unwritten.add(member)


def last_seen(member_no: int) -> datetime | None:
    """When this member last used the app, or None if they never have (or there is no database)."""
    seen = _seen_at.get(member_no)
    return datetime.fromtimestamp(seen, UTC) if seen is not None else None


async def flush_last_seen() -> None:
    """Write the times that moved since the last flush, then read the table back.

    A failure is logged and the members stay unwritten, so the next flush tries
    again. Writing one twice does no harm: GREATEST keeps the later time.
    """
    members = set(_unwritten)
    _unwritten.clear()
    try:
        if members:
            await db_upsert_last_seen({member: _seen_at[member] for member in members})
        for member, seen in (await db_list_last_seen()).items():
            if seen > _seen_at.get(member, 0):
                _seen_at[member] = seen
    # The database being away (down, restarting, unreachable) is a warning. An
    # SQL error - a missing table, a lost privilege - does not fix itself, so it
    # gets a traceback below.
    except (
        asyncpg.PostgresConnectionError,
        asyncpg.OperatorInterventionError,
        asyncpg.InterfaceError,
        OSError,
        TimeoutError,
    ) as exc:
        logger.warning("Failed to write or read last seen times: %s: %s", type(exc).__name__, exc)
        _unwritten.update(members)
    except Exception:
        logger.exception("Failed to write or read last seen times")
        _unwritten.update(members)


async def start_last_seen_flush() -> None:
    """Load the stored times, then flush every 5 minutes until shutdown() flushes one last time and stops it."""
    global _flusher, _stop_flushing
    await flush_last_seen()  # Nothing to write yet, so this only loads the table.
    _stop_flushing = asyncio.Event()

    async def flush_every_5_minutes() -> None:
        stopping = False
        while not stopping:
            try:
                await asyncio.wait_for(_stop_flushing.wait(), timeout=5 * 60)
                stopping = True
            except TimeoutError:
                pass
            await flush_last_seen()

    _flusher = asyncio.create_task(flush_every_5_minutes())
