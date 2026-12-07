"""Participant lookup, at three levels of detail, and the patrol write.

Every route is gated twice: `require_auth_user` says who is asking, and the
rules below say how much of the answer they get. "name" and "basic" need basic
access; "full" adds the health and dietary answers, so it needs a grant of its
own.

  * Avdelningsledare (`wsj27:al:<troop>`) may read their own troop at any level
    and nothing else. A health role raises how much of their troop they see,
    never whose records they can reach.
  * Kontingentledning (`wsj27:cmt...`) may read every participant at basic, and
    full with either of the health roles below.

Both can be true of one person, and then each rule applies where it applies.

One exception reaches past the troop: either of them may read the *name* of
any adult — any Avdelningsledare or Kontingentledning, by member number or as
the member-type listing. Those are the people who create, are assigned to and
write notes on cases, so a case shared with a leader can show who is on it.
Leaders' names are no secret: they have all met, and they are all in Discord.
A young participant's name still goes no further than their own troop and CMT.

Two rules cut across the levels, both about adults' own records. A participant
who is themselves an Avdelningsledare keeps their contact_info and forms_data
out of every response except to Kontingentledning with health authorisation — a
leader reading their own troop sees the young people in full and their fellow
leaders as names. And a participant who is Kontingentledning keeps their
forms_data for holders of `wsj27:access:cmt-health-info` alone, a role given by
hand (#45).

Every record at basic and full also carries `last_seen`: when the member last
used the app, or null if they never have (#48). It comes from Postgres rather
than Scoutnet, see active_users.py.
"""

import logging
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from .active_users import db_list_last_seen
from .authenctication import AuthUser, require_auth_user
from .config import get_settings
from .db import db_configured
from .scoutnet import ScoutnetRequestError, get_single_project, set_answer

# --- Settings and data classes ---

settings = get_settings()
logger = logging.getLogger(__name__)

InfoLevel = Literal["name", "basic", "full"]

TROOP_MAPPER = {"cmt": "Kontingentledning", "al": "Avdelningsledare", "ist": "IST"}

# Ordered, so `granted < required` is the whole check. A name is participant
# data like any other, hence the same cost as basic: someone with no access to a
# person must not be able to confirm they exist by asking for their name. Adults
# are the exception, see ADULT_MEMBER_TYPES.
NO_ACCESS, BASIC_ACCESS, FULL_ACCESS = 0, 1, 2
REQUIRED_ACCESS = {"name": BASIC_ACCESS, "basic": BASIC_ACCESS, "full": FULL_ACCESS}

# Either one unlocks health data. The first is the Support function's health
# people, slugified out of the Funktion/Roll CSV ("Hälsa" -> "halsa") - this
# also covers "Hälsa PL", since roles.py drops that suffix and mints the same
# role for both. The second is granted per person in the Scoutnet form and cuts
# across functions. Neither reaches Kontingentledning's own health answers, see
# `_withheld()`.
CMT_HEALTH_ROLE = "wsj27:cmt:support:halsa"
HEALTH_ROLES = frozenset({CMT_HEALTH_ROLE, "wsj27:legacy-access:Hälsa plus intern information"})

# Whose name any leader or CMT member may read, wherever they are (#22). Only
# the name: every other level still follows the troop rules.
ADULT_MEMBER_TYPES = frozenset({"Avdelningsledare", "Kontingentledning"})

NOT_FOUND = "Participant not found in project."


class PatrolUpdate(BaseModel):
    patrol: str | None = Field(None, max_length=100)  # None or "" removes the member's patrol


# --- Internal helpers ---


def _troop_access(user: AuthUser, troop: str | None) -> int:
    """How much of `troop`'s participants this caller may see.

    Pass None for a collection that is no troop — a member-type listing — so
    that only the contingent-wide grant can apply. Holding no leader troops
    means no troops, never all of them.
    """
    if troop and troop in user.role_suffixes("wsj27:al"):
        return FULL_ACCESS
    if not user.has_role("wsj27:cmt"):
        return NO_ACCESS
    return FULL_ACCESS if user.has_any_role(HEALTH_ROLES) else BASIC_ACCESS


def _authorize(
    user: AuthUser,
    troop: str | None,
    infolevel: InfoLevel,
    subject: str,
    not_found: str,
    member_type: str | None = None,
) -> None:
    """Raise unless the caller may read `troop` at `infolevel`.

    `member_type` is the participant's, or the listing's, when there is one:
    an adult's name is open to every leader and CMT member, troop or not.

    No access at all is a 404 carrying `not_found` — the same answer a record
    that genuinely is not there gets, so a refusal cannot be used to discover
    who exists. Access but not this much of it is a 403 rather than a quietly
    downgraded 200: a client has to be able to tell "no health answers
    recorded" from "you may not see them".
    """
    granted = _troop_access(user, troop)
    # Any troop at all, or CMT. Not `has_role("wsj27")`, which a service account
    # like wsj27:bulkread would pass.
    adult_name = infolevel == "name" and member_type in ADULT_MEMBER_TYPES
    if adult_name and (user.role_suffixes("wsj27:al") or user.has_role("wsj27:cmt")):
        granted = max(granted, BASIC_ACCESS)
    if granted == NO_ACCESS:
        logger.warning("Denied %s access to %s", user, subject)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)
    if granted < REQUIRED_ACCESS[infolevel]:
        logger.warning("Denied %s '%s' access to %s", user, infolevel, subject)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Info level '{infolevel}' requires authorisation for health and internal information.",
        )


def _withheld(user: AuthUser) -> dict[str, set[str]]:
    """Fields this caller does not get, keyed by the *participant's* member_type.

    Both entries are about who the participant is rather than which troop they
    are in, so the caller's side is answered once per request and applied row by
    row.

      * An Avdelningsledare's contact_info and forms_data are for
        Kontingentledning with health authorisation only, which is precisely the
        contingent-wide full grant — so ask for it with no troop, leaving the
        caller's own troop out of it. Being a leader of the troop is what does
        *not* count here, and passing None is what makes sure it cannot.
      * Kontingentledning's own forms_data needs `wsj27:access:cmt-health-info`,
        a role given by hand. Neither of the HEALTH_ROLES is enough: they cover
        the contingent's health work, not the contingent leadership's own
        answers. On its own the role opens nothing, since `infolevel=full` must
        be granted first; its holders are people in Health, who have that (#45).
    """
    withheld: dict[str, set[str]] = {}
    if _troop_access(user, None) != FULL_ACCESS:
        withheld["Avdelningsledare"] = {"contact_info", "forms_data"}
    if not user.has_role("wsj27:access:cmt-health-info"):
        withheld["Kontingentledning"] = {"forms_data"}
    return withheld


async def _last_seen(member_nos: list[int]) -> dict[int, datetime]:
    """When each of these members last used the app; those who never have are left out.

    Participants work without a database, so a missing or failing one gives
    every record a null last_seen rather than failing the request.
    """
    if not db_configured():
        return {}
    try:
        return await db_list_last_seen(member_nos)
    except Exception as exc:
        logger.warning("Could not read last seen times: %s: %s", type(exc).__name__, exc)
        return {}


def _project(
    participant: dict[str, Any],
    infolevel: InfoLevel,
    withheld: dict[str, set[str]],
    last_seen: dict[int, datetime],
) -> dict[str, Any]:
    """One participant cut down to `infolevel`, always as a new dict.

    Adults' own details are cut further than the level asked for: a leader
    reading their own troop gets the young people in full but their fellow
    leaders stripped of contact_info and forms_data, and Kontingentledning's
    health answers go only to the cmt-health-info role. Dropped from the
    record rather than refused, because a listing mixes both kinds of
    participant and a 403 would take the whole list down over one row.
    """
    if infolevel == "name":
        return {"member_no": participant["member_no"], "name": participant["name"]}

    drop = set() if infolevel == "full" else {"forms_data"}
    drop |= withheld.get(participant["member_type"], set())
    projected = {key: value for key, value in participant.items() if key not in drop}
    projected["last_seen"] = last_seen.get(participant["member_no"])
    return projected


# --- API routes ---

router = APIRouter()


@router.get(
    "/troopinfo",
    response_model=list,
    status_code=status.HTTP_200_OK,
    response_description="Every participant",
)
async def allinfo(
    infolevel: InfoLevel = Query("basic"),
    user: AuthUser = Depends(require_auth_user),
):
    """Every participant in the project, every troop and member type at once."""
    # The whole contingent is nobody's troop, so only the contingent-wide grant
    # can open it; a leader gets the 404 a troop that is not theirs gets.
    _authorize(user, None, infolevel, "all participants", "Troop not found in project.")

    withheld = _withheld(user)
    everyone = list(get_single_project().participants.values())
    last_seen = await _last_seen([p["member_no"] for p in everyone]) if infolevel != "name" else {}
    return [_project(p, infolevel, withheld, last_seen) for p in everyone]


@router.get(
    "/troopinfo/{troop_id}",
    response_model=list,
    status_code=status.HTTP_200_OK,
    response_description="Troop info",
)
async def troopinfo(
    troop_id: str,
    infolevel: InfoLevel = Query("basic"),
    user: AuthUser = Depends(require_auth_user),
):
    """Every participant in one troop, or in one member type."""
    troop_id = TROOP_MAPPER.get(troop_id, troop_id)

    # Authorised before the lookup, so an unauthorised caller gets the same
    # answer whether or not the troop exists. Only a numbered troop can be a
    # leader's own; a member-type listing is nobody's troop, hence None.
    is_troop = troop_id.isdigit()
    _authorize(
        user,
        troop_id if is_troop else None,
        infolevel,
        f"troop {troop_id}",
        "Troop not found in project.",
        member_type=None if is_troop else troop_id,
    )

    pdata = get_single_project()
    if troop_id.isdigit():
        tinfo = [p for p in pdata.participants.values() if p["troop"] == troop_id]
    elif troop_id != "Deltagare":
        tinfo = [p for p in pdata.participants.values() if p["member_type"] == troop_id]
    else:
        tinfo = []

    if not tinfo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Troop not found in project.",
        )

    withheld = _withheld(user)
    last_seen = await _last_seen([p["member_no"] for p in tinfo]) if infolevel != "name" else {}
    return [_project(p, infolevel, withheld, last_seen) for p in tinfo]


@router.get(
    "/individual/{member_id}",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    response_description="Individual info",
)
async def individualinfo(
    member_id: int,
    infolevel: InfoLevel = Query("basic"),
    user: AuthUser = Depends(require_auth_user),
):
    """One participant, by member number."""
    pdata = get_single_project()
    meminfo = pdata.participants.get(member_id)
    if not meminfo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=NOT_FOUND,
        )

    # The participant's own troop is what decides this, so unlike troopinfo the
    # lookup has to come first. Same 404 detail as above, for the same reason.
    _authorize(user, meminfo["troop"], infolevel, f"member {member_id}", NOT_FOUND, meminfo["member_type"])

    if infolevel == "name":
        # Narrower than "name" elsewhere: the caller asked by member number, so
        # the number is not news. Kept as it was, to not move a response shape.
        return {"name": meminfo["name"]}

    return _project(meminfo, infolevel, _withheld(user), await _last_seen([member_id]))


@router.post(
    "/{member_id}/patrol",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    response_description="The member's patrol after the write",
)
async def set_patrol(
    member_id: int,
    update: PatrolUpdate,
    user: AuthUser = Depends(require_auth_user),
):
    """Set (or clear) one participant's patrol. Only for the leaders of their troop.

    Written straight to Scoutnet's Patrull question, where it can also be edited
    by hand. Deltagare only: IST patrols are filled in Scoutnet by a job of
    their own, and leaders do not answer the form Patrull is on.

    `role_suffixes`, not `has_role("wsj27:al")`: a leader of troop 17 may write
    to troop 17 and nothing else.
    """
    meminfo = get_single_project().participants.get(member_id)
    if (
        not meminfo
        or meminfo["member_type"] != "Deltagare"
        or not meminfo["troop"]
        or meminfo["troop"] not in user.role_suffixes("wsj27:al")
    ):
        logger.warning("Denied %s patrol write to member %s", user, member_id)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)

    patrol = (update.patrol or "").strip()
    logger.info("%s set patrol %r for member %s", user, patrol, member_id)
    try:
        await set_answer(member_id, "120104", patrol)
    except ScoutnetRequestError as exc:
        logger.error("Patrol write for member %s failed: %s", member_id, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not store in Scoutnet.") from exc

    # Only after Scoutnet has committed, so the record's `patrol` shows the
    # change at once rather than at the next Scoutnet refresh.
    meminfo["patrol"] = patrol
    return {"member_no": member_id, "patrol": patrol}
