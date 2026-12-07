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
from datetime import datetime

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
    """Cancel the pending sweep timer, e.g. on application shutdown."""
    global _sweep_task
    async with _lock:
        if _sweep_task is not None:
            _sweep_task.cancel()
            _sweep_task = None


# --- Last seen (#48) ---
#
# Every authenticated request by a member counts as use, but the stored time
# only moves when this replica last wrote it more than 15 minutes ago: a handful
# of writes per member per hour at most, each in the background so no request
# waits on Postgres. Replicas each throttle on their own, so two may write close
# together; GREATEST keeps the later time whichever arrives last.
#
# Service accounts carry no member number and impersonated sessions are skipped
# by the caller (require_auth_user), so neither ever creates or moves a time.

# member_no -> time.monotonic() of this replica's last write for them.
_last_written: dict[int, float] = {}
# Running writes, held until they finish: create_task keeps only a weak reference.
_last_seen_tasks: set[asyncio.Task] = set()


async def db_init_last_seen_table() -> None:
    await db_execute("""
        CREATE TABLE IF NOT EXISTS member_last_seen (
            member_no  BIGINT       PRIMARY KEY,
            last_seen  TIMESTAMPTZ  NOT NULL
        )
    """)


async def db_upsert_last_seen(member_no: int) -> None:
    await db_execute(
        """
        INSERT INTO member_last_seen (member_no, last_seen) VALUES ($1, NOW())
        ON CONFLICT (member_no) DO UPDATE SET last_seen = GREATEST(member_last_seen.last_seen, EXCLUDED.last_seen)
        """,
        member_no,
    )


async def db_list_last_seen(member_nos: list[int]) -> dict[int, datetime]:
    rows = await db_fetch(
        "SELECT member_no, last_seen FROM member_last_seen WHERE member_no = ANY($1::bigint[])", member_nos
    )
    return {row["member_no"]: row["last_seen"] for row in rows or []}


def record_last_seen(member_no: str) -> None:
    """Note that this member just used the app, in the background and at most every 15 minutes."""
    if not db_configured() or not member_no.isdigit():
        return
    member = int(member_no)
    now = time.monotonic()
    if now - _last_written.get(member, -1e9) < 15 * 60:
        return
    # Set before the write, so the requests that arrive while it runs don't each start one.
    _last_written[member] = now

    def _done(task: asyncio.Task) -> None:
        _last_seen_tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            # Forgotten, so the member's next request tries again.
            _last_written.pop(member, None)
            logger.warning("Failed to record last seen for %s: %s: %s", member, type(exc).__name__, exc)

    task = asyncio.create_task(db_upsert_last_seen(member))
    _last_seen_tasks.add(task)
    task.add_done_callback(_done)
