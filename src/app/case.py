"""Case management: cases and the notes attached to them.

A case tracks an issue for the contingent through the notes added to it, until
it is closed. It is about one or more people (`about_person_ids`), about a troop
as a whole (`troop`, no people), or about neither, e.g. a broken-down hire car;
then its title and tags say what it is about. Only an `avdelning` case must name
a troop, because that is what decides which leaders reach it. Who a case is
about can be changed later, and each change adds a note saying who was added and
who removed, so the notes keep the history.

Who may reach a case is decided by its `type`, its `secrecy_level` and its
`extra_access` list; the rules are spelled out at the top of the internal helpers. Each
type in `CASE_TYPES` names the roles that give it, and an `avdelning` case is also
limited to the leaders of its own troop. A case the caller may not reach answers
404, the same as one that does not exist. A closed case can be reopened, and
nothing else about it can be changed until it is. Closing and reopening each
add a note saying so, since reopening clears who closed the case and when.

Value rules (`type`, `secrecy_level` range) are deliberately enforced here in
code, not as DB CHECK constraints: the schema is still in flux, and
`db_init_tables()` only ever runs `CREATE TABLE IF NOT EXISTS`, so a
constraint baked in at creation time would silently go stale against an
already-existing table the next time a rule changes.

`secrecy_level` is on cases and notes; a note's may not be lower than its
case's. `extra_access` (scoutnet member IDs) is on cases only.

`about_person_ids`, `extra_access` and `tags` are plain array columns directly
on `cases` (and `tags` on `case_notes` too), not normalized lookup tables — see
tags-as-plain-arrays in project memory for why. Their `PUT` routes all replace
the whole list; none merges with what is already there.

Tags are free text, but each is stored in one spelling (see `_normalize_tag`),
so that "prioriterat" and "Prioriterat" are the same tag. The tag filter ignores
case, so a row stored before a seed tag was added or respelled is still found.
`SEED_TAGS` are always in the tag list, so there is something to pick from
before any case uses them.

Notes are immutable once created, apart from their tags and the pictures their
author attaches — there is no endpoint to edit or delete one. `GET
/{case_id}/notes` logs the read (`case_note_read_log`, one row per call, not
deduplicated); every other read, including the case listing and the pictures,
does not.

An attachment is a picture on a note, readable by whoever may read the note. It
is re-encoded as JPEG on arrival, which also drops its EXIF (location included),
and kept as two files under `PERSIST_DIR/attachments`, named by its row id: the
picture and a thumbnail. Nothing deletes them, as nothing deletes notes or cases.
"""

import asyncio
import io
import logging
import os
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from pydantic import AfterValidator, BaseModel, Field

from .authenctication import AuthUser, require_auth_user
from .config import get_settings
from .db import db_execute, db_fetch, db_fetchrow, db_transaction
from .scoutnet import get_single_project

# --- Settings and data classes ---

settings = get_settings()
logger = logging.getLogger(__name__)

ATTACHMENT_DIR = settings.PERSIST_DIR / "attachments"
# Above twice this, Pillow refuses to decode at all; a 48 MP phone photo is well below.
Image.MAX_IMAGE_PIXELS = 50_000_000

# Finite but extendable set of case types, each with the roles that give it; any one
# of them is enough. An avdelning case needs the leader role for its own troop:
# wsj27:al:17 reaches troop 17's cases, and a bare wsj27:al reaches none.
CASE_TYPES = {
    "hälsa": ["wsj27:cmt:support:halsa"],
    "avdelningssupport": [
        "wsj27:cmt:support:avdelningssupport",
        "wsj27:cmt:support:specialsupport",
        "wsj27:cmt:support:fa",
        "wsj27:cmt:support:fa-cet",
    ],
    "cmt": ["wsj27:cmt"],
    "avdelning": ["wsj27:al"],
}

# Always offered by GET /cases/tags. Suggestions only: any other tag is allowed too.
SEED_TAGS = ["Prioriterat", "HoC", "Admin", "Program", "Kommunikation", "Support", "Avdelningssupport", "IST-support"]
_SEED_SPELLINGS = {tag.casefold(): tag for tag in SEED_TAGS}


def _normalize_tag(tag: str) -> str:
    """Spaces trimmed and collapsed, and the first letter in upper case; a seed tag keeps its own spelling.

    Only the first letter changes, so "HoC" and "IST-support" survive as typed,
    unlike with str.capitalize().
    """
    tag = " ".join(tag.split())
    return _SEED_SPELLINGS.get(tag.casefold(), tag[:1].upper() + tag[1:])


def _normalize_tags(tags: list[str]) -> list[str]:
    """Each tag normalized, with empty ones and repeats dropped, in the order sent."""
    return list(dict.fromkeys(tag for tag in map(_normalize_tag, tags) if tag))


Tags = Annotated[list[str], AfterValidator(_normalize_tags)]


class CaseCreate(BaseModel):
    secrecy_level: int = Field(
        3,
        ge=1,
        le=5,
        description="1 (least secret) to 5 (most secret). Used in access control. 1 and 2 are not in use yet.",
    )
    title: str
    type: str = Field(
        description="One of the values from `GET /cases/types`. Used as a filter in searches and in access control."
    )
    about_person_ids: list[int] = Field(
        default_factory=list, description="Member IDs. Empty for a case about a troop, or about neither."
    )
    troop: str = Field(
        "",
        description=(
            "Troop number or function name, as a string (e.g. the `<troop>` in the `wsj27:al:<troop>` role). "
            "Required for an `avdelning` case; otherwise a free label, empty when the case belongs to no troop."
        ),
    )
    extra_access: list[int] = Field(
        default_factory=list,
        description=(
            "Member IDs given access on top of the case type's roles. Not allowed on level 4. "
            "A member whose roles give no case type at all still cannot open the case."
        ),
    )
    tags: Tags = Field(
        default_factory=list,
        description=(
            "Free-form labels, stored with spaces trimmed and the first letter in upper case. "
            "`GET /cases/tags` lists those in use and the predefined ones."
        ),
    )


class Case(BaseModel):
    id: int
    created_at: datetime
    creator_id: int
    secrecy_level: int
    title: str
    type: str
    about_person_ids: list[int]
    assigned_to_id: int | None
    troop: str
    latest_note_at: datetime | None
    closed: bool
    closed_at: datetime | None
    closed_by_id: int | None
    extra_access: list[int]
    tags: list[str]


class AboutPersonsUpdate(BaseModel):
    about_person_ids: list[int]


class ExtraAccessUpdate(BaseModel):
    extra_access: list[int]


class TagsUpdate(BaseModel):
    tags: Tags


class AssigneeUpdate(BaseModel):
    assigned_to_id: int | None


class TitleUpdate(BaseModel):
    title: str = Field(min_length=1)


class NoteCreate(BaseModel):
    secrecy_level: int | None = Field(
        None, ge=1, le=5, description="Must be >= the case's own secrecy_level. Defaults to the case's."
    )
    title: str
    note: str
    tags: Tags = Field(default_factory=list)


class Attachment(BaseModel):
    id: int
    created_at: datetime
    creator_id: int
    filename: str = Field(description="As uploaded. The stored picture is always a JPEG, whatever this says.")
    content_type: str
    width: int = Field(description="Of the stored picture, in pixels; at most 2048 either way.")
    height: int
    size: int = Field(description="Of the stored picture, in bytes.")


class Note(BaseModel):
    id: int
    case_id: int
    created_at: datetime
    creator_id: int
    secrecy_level: int
    title: str
    note: str
    tags: list[str]
    attachments: list[Attachment] = Field(
        default_factory=list,
        description=(
            "Pictures, oldest first. Fetch each from `.../attachments/{id}`, adding `?thumbnail=true` for its thumbnail."
        ),
    )


# --- Database functions ---


async def db_init_tables() -> None:
    logger.info("Initializing case database tables")
    await db_execute("""
        CREATE TABLE IF NOT EXISTS cases (
            id                BIGSERIAL    PRIMARY KEY,
            created_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            creator_id        BIGINT       NOT NULL,
            secrecy_level     SMALLINT     NOT NULL,
            title             TEXT         NOT NULL,
            type              TEXT         NOT NULL,
            about_person_ids  BIGINT[]     NOT NULL DEFAULT '{}',
            assigned_to_id    BIGINT,
            troop             TEXT         NOT NULL,
            latest_note_at    TIMESTAMPTZ,
            closed            BOOLEAN      NOT NULL DEFAULT false,
            closed_at         TIMESTAMPTZ,
            closed_by_id      BIGINT,
            extra_access      BIGINT[]     NOT NULL DEFAULT '{}',
            tags              TEXT[]       NOT NULL DEFAULT '{}'
        )
    """)
    await db_execute("CREATE INDEX IF NOT EXISTS cases_assigned_to_idx   ON cases (assigned_to_id)")
    await db_execute("CREATE INDEX IF NOT EXISTS cases_troop_idx         ON cases (troop)")
    await db_execute("CREATE INDEX IF NOT EXISTS cases_created_at_idx    ON cases (created_at)")
    await db_execute("CREATE INDEX IF NOT EXISTS cases_closed_idx        ON cases (closed)")
    await db_execute("CREATE INDEX IF NOT EXISTS cases_type_idx          ON cases (type)")

    await db_execute("""
        CREATE TABLE IF NOT EXISTS case_notes (
            id             BIGSERIAL    PRIMARY KEY,
            case_id        BIGINT       NOT NULL REFERENCES cases (id),
            created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            creator_id     BIGINT       NOT NULL,
            secrecy_level  SMALLINT     NOT NULL,
            title          TEXT         NOT NULL,
            note           TEXT         NOT NULL,
            tags           TEXT[]       NOT NULL DEFAULT '{}'
        )
    """)
    await db_execute("CREATE INDEX IF NOT EXISTS case_notes_case_id_idx ON case_notes (case_id)")

    await db_execute("""
        CREATE TABLE IF NOT EXISTS case_note_read_log (
            id         BIGSERIAL    PRIMARY KEY,
            case_id    BIGINT       NOT NULL REFERENCES cases (id),
            reader_id  BIGINT       NOT NULL,
            timestamp  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
        )
    """)
    await db_execute("CREATE INDEX IF NOT EXISTS case_note_read_log_case_id_idx ON case_note_read_log (case_id)")

    await db_execute("""
        CREATE TABLE IF NOT EXISTS case_note_attachments (
            id            BIGSERIAL    PRIMARY KEY,
            case_id       BIGINT       NOT NULL REFERENCES cases (id),
            note_id       BIGINT       NOT NULL REFERENCES case_notes (id),
            created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            creator_id    BIGINT       NOT NULL,
            filename      TEXT         NOT NULL,
            content_type  TEXT         NOT NULL,
            width         INTEGER      NOT NULL,
            height        INTEGER      NOT NULL,
            size          INTEGER      NOT NULL
        )
    """)
    await db_execute("CREATE INDEX IF NOT EXISTS case_note_attachments_note_id_idx ON case_note_attachments (note_id)")

    await db_execute("CREATE INDEX IF NOT EXISTS cases_about_persons_idx ON cases USING GIN (about_person_ids)")
    await db_execute("CREATE INDEX IF NOT EXISTS cases_tags_idx      ON cases USING GIN (tags)")
    await db_execute("CREATE INDEX IF NOT EXISTS case_notes_tags_idx ON case_notes USING GIN (tags)")

    logger.info("Case database tables ready")


# Cases


async def db_insert_case(creator_id: int, case: CaseCreate):
    return await db_fetchrow(
        """
        INSERT INTO cases (creator_id, secrecy_level, title, type, about_person_ids, troop, extra_access, tags)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        RETURNING *
        """,
        creator_id,
        case.secrecy_level,
        case.title,
        case.type,
        case.about_person_ids,
        case.troop,
        case.extra_access,
        case.tags,
    )


async def db_get_case(case_id: int):
    return await db_fetchrow("SELECT * FROM cases WHERE id = $1", case_id)


async def db_list_cases(
    about_person_id: int | None = None,
    troop: str | None = None,
    type: str | None = None,
    tag: str | None = None,
    not_older_than: datetime | None = None,
    include_closed: bool = True,
):
    """Newest first, narrowed by whichever filters are given. Says nothing about who may see them."""
    args = []
    conditions = []

    if about_person_id is not None:
        args.append(about_person_id)
        conditions.append(f"about_person_ids @> ARRAY[${len(args)}]::BIGINT[]")
    if troop is not None:
        args.append(troop)
        conditions.append(f"troop = ${len(args)}")
    if type is not None:
        args.append(type)
        conditions.append(f"type = ${len(args)}")
    if not_older_than is not None:
        args.append(not_older_than)
        conditions.append(f"created_at >= ${len(args)}")
    if not include_closed:
        conditions.append("NOT closed")
    if tag is not None:
        args.append(tag)
        conditions.append(f"EXISTS (SELECT 1 FROM unnest(tags) AS t WHERE lower(t) = lower(${len(args)}))")

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return await db_fetch(f"SELECT * FROM cases {where_clause} ORDER BY created_at DESC", *args)


async def db_update_case(case_id: int, column: str, value):
    """Set one column. `column` always comes from the code, never from the request."""
    return await db_fetchrow(f"UPDATE cases SET {column} = $2 WHERE id = $1 RETURNING *", case_id, value)


async def db_update_about_person_ids(
    case_id: int, about_person_ids: list[int], creator_id: int, secrecy_level: int, note: NoteCreate
):
    """Set who the case is about and add the note that says so, in one transaction. Returns the case."""
    async with db_transaction() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO case_notes (case_id, creator_id, secrecy_level, title, note, tags)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING *
            """,
            case_id,
            creator_id,
            secrecy_level,
            note.title,
            note.note,
            note.tags,
        )
        return await conn.fetchrow(
            "UPDATE cases SET about_person_ids = $2, latest_note_at = $3 WHERE id = $1 RETURNING *",
            case_id,
            about_person_ids,
            row["created_at"],
        )


async def db_close_case(case_id: int, closed_by_id: int, secrecy_level: int):
    """Close the case and add the note that says so, in one transaction. None if it was closed already.

    NOW() is the same all through a transaction, so latest_note_at is the note's created_at.
    """
    async with db_transaction() as conn:
        row = await conn.fetchrow(
            """
            UPDATE cases
            SET closed = true, closed_at = NOW(), closed_by_id = $2, latest_note_at = NOW()
            WHERE id = $1 AND NOT closed
            RETURNING *
            """,
            case_id,
            closed_by_id,
        )
        if row is not None:
            await conn.execute(
                "INSERT INTO case_notes (case_id, creator_id, secrecy_level, title, note) VALUES ($1, $2, $3, $4, $5)",
                case_id,
                closed_by_id,
                secrecy_level,
                "Closed the case",  # what Campfire recognizes the note by
                "Avslutade ärendet",  # what it shows until it does
            )
        return row


async def db_reopen_case(case_id: int, reopened_by_id: int, secrecy_level: int):
    """Reopen the case and add the note that says so, in one transaction. None if it was open already."""
    async with db_transaction() as conn:
        row = await conn.fetchrow(
            """
            UPDATE cases
            SET closed = false, closed_at = NULL, closed_by_id = NULL, latest_note_at = NOW()
            WHERE id = $1 AND closed
            RETURNING *
            """,
            case_id,
        )
        if row is not None:
            await conn.execute(
                "INSERT INTO case_notes (case_id, creator_id, secrecy_level, title, note) VALUES ($1, $2, $3, $4, $5)",
                case_id,
                reopened_by_id,
                secrecy_level,
                "Reopened the case",  # what Campfire recognizes the note by
                "Återöppnade ärendet",  # what it shows until it does
            )
        return row


# Notes


async def db_insert_note(case_id: int, creator_id: int, secrecy_level: int, note: NoteCreate):
    """Also moves the case's latest_note_at to the new note."""
    async with db_transaction() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO case_notes (case_id, creator_id, secrecy_level, title, note, tags)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING *
            """,
            case_id,
            creator_id,
            secrecy_level,
            note.title,
            note.note,
            note.tags,
        )
        await conn.execute("UPDATE cases SET latest_note_at = $2 WHERE id = $1", case_id, row["created_at"])
        return row


async def db_get_note(case_id: int, note_id: int):
    return await db_fetchrow("SELECT * FROM case_notes WHERE case_id = $1 AND id = $2", case_id, note_id)


async def db_list_notes(case_ids: list[int]):
    """The notes of these cases, newest first."""
    return await db_fetch("SELECT * FROM case_notes WHERE case_id = ANY($1) ORDER BY created_at DESC", case_ids)


async def db_update_note_tags(case_id: int, note_id: int, tags: list[str]):
    return await db_fetchrow(
        "UPDATE case_notes SET tags = $3 WHERE case_id = $1 AND id = $2 RETURNING *", case_id, note_id, tags
    )


async def db_log_note_read(case_id: int, reader_id: int) -> None:
    await db_execute("INSERT INTO case_note_read_log (case_id, reader_id) VALUES ($1, $2)", case_id, reader_id)


# Attachments


async def db_insert_attachment(
    case_id: int,
    note_id: int,
    creator_id: int,
    filename: str,
    width: int,
    height: int,
    picture: bytes,
    thumbnail: bytes,
):
    """The row and its two files. The files are written before the row commits, so a failed write leaves no row."""
    async with db_transaction() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO case_note_attachments (case_id, note_id, creator_id, filename, content_type, width, height, size)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING *
            """,
            case_id,
            note_id,
            creator_id,
            filename,
            "image/jpeg",
            width,
            height,
            len(picture),
        )
        # Inside the transaction, so a failed write leaves no row. But db.py takes
        # an OSError inside a transaction for Postgres being away (503), and a full
        # or read-only volume is not that: re-raise it as something else.
        try:
            await asyncio.to_thread(_write_attachment, row["id"], picture, thumbnail)
        except OSError as exc:
            raise RuntimeError(f"Could not write attachment {row['id']}: {exc}") from exc
        return row


async def db_get_attachment(note_id: int, attachment_id: int):
    return await db_fetchrow(
        "SELECT * FROM case_note_attachments WHERE note_id = $1 AND id = $2", note_id, attachment_id
    )


async def db_list_attachments(note_ids: list[int]):
    """The attachments of these notes, oldest first."""
    return await db_fetch("SELECT * FROM case_note_attachments WHERE note_id = ANY($1) ORDER BY id", note_ids)


async def db_count_attachments(note_id: int) -> int:
    return (await db_fetchrow("SELECT count(*) FROM case_note_attachments WHERE note_id = $1", note_id))[0]


# --- Internal helpers ---

# Who reaches a case, by its secrecy_level (1-2 are not in use yet):
#   3  its role holders, and its grantees (the members on its extra_access)
#   4  its role holders only; the case cannot have extra_access
#   5  its creator, while still holding the role, and its grantees
# Grantees may do what role holders may, except change extra_access or write a
# level 4 note. A note's own level only matters when it is above its case's: a
# level 4 note is for role holders alone, a level 5 note for its author alone.
#
# The case and tag lists are filtered with these same functions after the query,
# not in SQL, so that the rules exist in one place. With a few thousand cases at
# most, reading the rows a caller cannot see costs little.


def _types_for(user: AuthUser) -> list[str]:
    """The types the user may create cases of. With none, all of /cases is closed to them."""
    return [
        case_type
        for case_type, roles in CASE_TYPES.items()
        if user.has_any_role(roles) and (case_type != "avdelning" or user.role_suffixes("wsj27:al"))
    ]


def _holds_role(user: AuthUser, case_type: str, troop: str) -> bool:
    """Holds the role that a case of this type, for this troop, needs."""
    if case_type == "avdelning":
        return user.has_role(f"wsj27:al:{troop}")
    return case_type in CASE_TYPES and user.has_any_role(CASE_TYPES[case_type])


def _is_role_holder(user: AuthUser, case) -> bool:
    """Holds the role the case needs. On a level 5 case only its creator counts."""
    if case["secrecy_level"] == 5 and case["creator_id"] != user.user_id:
        return False
    return _holds_role(user, case["type"], case["troop"])


def _is_grantee(user: AuthUser, case) -> bool:
    """On the case's extra_access. A level 4 case has none, even if one slipped in."""
    return case["secrecy_level"] != 4 and user.user_id in case["extra_access"]


def _reaches(user: AuthUser, case) -> bool:
    return _is_role_holder(user, case) or _is_grantee(user, case)


def _may_read_note(user: AuthUser, case, note) -> bool:
    """For someone who reaches the case."""
    if note["secrecy_level"] <= case["secrecy_level"]:
        return True
    if note["secrecy_level"] == 4:
        return _is_role_holder(user, case)
    return note["creator_id"] == user.user_id


def _members_with_access(case) -> list[int]:
    """The participants who can open the case: the two checks every caller meets, run for each of them.

    Those are some case type at all (_require_case_user) and reaching the case
    (_case), so a grantee whom /cases refuses everything is left out. Roles come
    from the Scoutnet cache here rather than from a token, so someone whose roles
    are not in it (a local test user, say) is not listed.
    """
    people = [
        AuthUser.model_construct(member_no=str(member_no), roles=info.get("roles") or [])
        for member_no, info in get_single_project().participants.items()
    ]
    return sorted(person.user_id for person in people if _types_for(person) and _reaches(person, case))


def _check_extra_access(secrecy_level: int, extra_access: list[int]) -> None:
    if secrecy_level == 4 and extra_access:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="A secrecy level 4 case cannot have extra_access"
        )


def _check_in_troop(case_type: str, troop: str, member_ids: list[int]) -> None:
    """An avdelning case can only be about members of its own troop."""
    if case_type != "avdelning":
        return
    participants = get_single_project().participants
    for member_id in member_ids:
        # Same answer for someone missing and someone in another troop, so a
        # leader cannot use this to find out who is in the contingent.
        person = participants.get(member_id)
        if not person or person["troop"] != troop:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Member {member_id} is not in troop {troop}"
            )


def _about_change_note(added: list[int], removed: list[int]) -> NoteCreate:
    """The note that records a change of who a case is about, by member ID."""
    lines = [f"{label}: {', '.join(map(str, ids))}" for label, ids in (("Added", added), ("Removed", removed)) if ids]
    return NoteCreate(title="Changed who the case is about", note="\n".join(lines))


async def _require_case_user(user: AuthUser = Depends(require_auth_user)) -> AuthUser:
    if not _types_for(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No access to cases")
    return user


async def _case(case_id: int, user: AuthUser = Depends(_require_case_user)):
    """The case, if the caller reaches it."""
    row = await db_get_case(case_id)
    if row is None or not _reaches(user, row):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")
    return row


async def _open_case(case=Depends(_case)):
    """The case, if it is also open to changes."""
    if case["closed"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Case is closed")
    return case


async def _readable_note(case, note_id: int, user: AuthUser):
    """The note, if it is on this case and the caller may read it."""
    note = await db_get_note(case["id"], note_id)
    if note is None or not _may_read_note(user, case, note):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")
    return note


async def _with_attachments(notes) -> list[Note]:
    rows = await db_list_attachments([note["id"] for note in notes])
    return [Note(**note, attachments=[Attachment(**r) for r in rows if r["note_id"] == note["id"]]) for note in notes]


def _process_picture(data: bytes) -> tuple[bytes, bytes, int, int]:
    """The picture and its thumbnail as fresh JPEGs, and the picture's size. ValueError if it is no picture."""
    try:
        image = Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"])
        image = ImageOps.exif_transpose(image)  # upright, before the EXIF is gone
        if image.has_transparency_data:  # onto white, or what is transparent turns black, often like what is drawn
            image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image.convert("RGBA"))
        image = image.convert("RGB")
    except (OSError, Image.DecompressionBombError) as e:
        raise ValueError(str(e)) from e
    image.thumbnail((2048, 2048))
    width, height = image.size
    picture = io.BytesIO()
    image.save(picture, "JPEG", quality=85)  # without exif=, nothing of the original's EXIF is written
    image.thumbnail((320, 320))
    thumbnail = io.BytesIO()
    image.save(thumbnail, "JPEG", quality=80)
    return picture.getvalue(), thumbnail.getvalue(), width, height


def _write_attachment(attachment_id: int, picture: bytes, thumbnail: bytes) -> None:
    ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in ((f"{attachment_id}.jpg", picture), (f"{attachment_id}.thumb.jpg", thumbnail)):
        tmp = ATTACHMENT_DIR / f"{name}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, ATTACHMENT_DIR / name)


# --- API routes ---

router = APIRouter(responses={403: {"description": "The caller's roles give no access to cases, or not to this."}})


@router.post(
    "",
    response_model=Case,
    status_code=status.HTTP_201_CREATED,
    summary="Create a case",
    description=(
        "Opens a new case. `about_person_ids` may be left empty for a case about a "
        "troop as a whole rather than some of its people, and both it and `troop` may be "
        "omitted for a case about something else, e.g. a broken-down hire car; "
        "the title and tags then say what it is about.\n\n"
        "`troop` is a string and can also hold a function name, e.g., CMT. "
        "For an `avdelning` case it is required and must be one of the caller's "
        "own troops, and everyone in `about_person_ids` must be in it."
    ),
    responses={
        201: {"description": "The created case."},
        403: {"description": "The caller may not create this type of case for this troop."},
        422: {
            "description": (
                "Unknown `type`, an `avdelning` case without a troop, a person outside the troop, "
                "secrecy level 1-2, or level 4 with `extra_access`."
            )
        },
    },
)
async def create_case(case: CaseCreate, user: AuthUser = Depends(_require_case_user)):
    if case.type not in CASE_TYPES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid case type: {case.type}")
    if case.type == "avdelning" and not case.troop:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="An avdelning case needs a troop")
    if not _holds_role(user, case.type, case.troop):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=f"No access to {case.type} cases for {case.troop}"
        )
    _check_in_troop(case.type, case.troop, case.about_person_ids)
    if case.secrecy_level < 3:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Secrecy levels 1 and 2 are not in use yet"
        )
    _check_extra_access(case.secrecy_level, case.extra_access)
    row = await db_insert_case(user.user_id, case)
    return Case(**row)


@router.get(
    "",
    response_model=list[Case],
    status_code=status.HTTP_200_OK,
    summary="List cases",
    description=(
        "Newest first, filtered by whichever of the query parameters are given. "
        "`about_person_id` matches cases that have that member among their `about_person_ids`, "
        "and `tag` cases carrying that tag, in any case. Closed cases are left out "
        "unless `include_closed=true`."
    ),
    responses={200: {"description": "The matching cases."}},
)
async def list_cases(
    about_person_id: int | None = None,
    troop: str | None = None,
    type: str | None = None,
    tag: str | None = None,
    not_older_than: datetime | None = None,
    include_closed: bool = False,
    user: AuthUser = Depends(_require_case_user),
):
    if tag is not None:
        tag = _normalize_tag(tag)
    rows = await db_list_cases(about_person_id, troop, type, tag, not_older_than, include_closed)
    # The filters can only narrow the list: which cases the caller reaches is decided here, as for a single case.
    return [Case(**row) for row in rows if _reaches(user, row)]


@router.post(
    "/{case_id}/close",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Close a case",
    description=(
        "Sets `closed`, `closed_at` and `closed_by_id` (to the caller), and adds a note by the caller, "
        "at the case's level, titled `Closed the case`. Closed cases reject new notes."
    ),
    responses={
        200: {"description": "The closed case."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is already closed."},
    },
)
async def close_case(case_id: int, case=Depends(_open_case), user: AuthUser = Depends(_require_case_user)):
    row = await db_close_case(case_id, user.user_id, case["secrecy_level"])
    if row is None:  # closed since it was looked up
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Case is closed")
    return Case(**row)


@router.post(
    "/{case_id}/reopen",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Reopen a case",
    description=(
        "Clears `closed`, `closed_at` and `closed_by_id`, and adds a note by the caller, "
        "at the case's level, titled `Reopened the case`."
    ),
    responses={
        200: {"description": "The reopened case."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is not closed."},
    },
)
async def reopen_case(case_id: int, case=Depends(_case), user: AuthUser = Depends(_require_case_user)):
    if not case["closed"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Case is not closed")
    row = await db_reopen_case(case_id, user.user_id, case["secrecy_level"])
    if row is None:  # reopened since it was looked up
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Case is not closed")
    return Case(**row)


@router.post(
    "/{case_id}/notes",
    response_model=Note,
    status_code=status.HTTP_201_CREATED,
    summary="Add a note to a case",
    description=(
        "Also bumps the case's `latest_note_at`. Rejected if the case is closed, "
        "or if the note's `secrecy_level` is lower than the case's. Only the "
        "case type's role holders may write a level 4 note."
    ),
    responses={
        201: {"description": "The created note."},
        403: {"description": "A level 4 note, from someone who is not one of the case type's role holders."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
        422: {"description": "The note's secrecy_level is lower than the case's."},
    },
)
async def create_note(
    case_id: int, note: NoteCreate, case=Depends(_open_case), user: AuthUser = Depends(_require_case_user)
):
    secrecy_level = case["secrecy_level"] if note.secrecy_level is None else note.secrecy_level
    if secrecy_level < case["secrecy_level"]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Note secrecy level must be equal or higher than the case's secrecy level",
        )
    if secrecy_level == 4 and not _is_role_holder(user, case):
        # Level 4 keeps grantees out; one of them must not slip notes past the others.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the case type's own roles may do this")

    row = await db_insert_note(case_id, user.user_id, secrecy_level, note)
    return Note(**row)


@router.get(
    "/{case_id}/notes",
    response_model=list[Note],
    status_code=status.HTTP_200_OK,
    summary="List a case's notes",
    description=(
        "Newest first. Unlike other reads in this API, this one is logged — each "
        "call adds a row to `case_note_read_log` for this case and caller, "
        "regardless of whether there are new notes to see."
    ),
    responses={
        200: {"description": "The case's notes."},
        404: {"description": "No case with this id that the caller can reach."},
    },
)
async def get_case_notes(case_id: int, case=Depends(_case), user: AuthUser = Depends(_require_case_user)):
    rows = await db_list_notes([case_id])
    await db_log_note_read(case_id, user.user_id)
    return await _with_attachments([row for row in rows if _may_read_note(user, case, row)])


@router.get(
    "/{case_id}/access",
    response_model=list[int],
    status_code=status.HTTP_200_OK,
    summary="List who has access to a case",
    description=(
        "Member IDs of the participants who can open the case: those whose roles "
        "reach it at its secrecy level, and those on its `extra_access` whose roles "
        "give them some case type (anyone else is refused all of `/cases`). These "
        "are the members the case can be assigned to."
    ),
    responses={
        200: {"description": "Member IDs, ascending."},
        404: {"description": "No case with this id that the caller can reach."},
    },
)
async def get_case_access(case_id: int, case=Depends(_case)):
    return _members_with_access(case)


@router.put(
    "/{case_id}/about_person_ids",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Replace who a case is about",
    description=(
        "Whole-list replace, not a merge — send the complete list of member IDs the case is about. "
        "A change adds a note at the case's secrecy level, written by the caller, that lists by member ID "
        "who was added and who removed; sending the same people again changes nothing. On an `avdelning` "
        "case everyone added must be in its troop. Changes no one's access."
    ),
    responses={
        200: {"description": "The case with its about_person_ids replaced."},
        403: {"description": "The caller is a grantee, not one of the case type's role holders."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
        422: {"description": "On an `avdelning` case, someone added who is not in its troop."},
    },
)
async def update_case_about_person_ids(
    case_id: int, update: AboutPersonsUpdate, case=Depends(_open_case), user: AuthUser = Depends(_require_case_user)
):
    if not _is_role_holder(user, case):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the case type's own roles may do this")
    added = [member_id for member_id in update.about_person_ids if member_id not in case["about_person_ids"]]
    removed = [member_id for member_id in case["about_person_ids"] if member_id not in update.about_person_ids]
    if not added and not removed:
        return Case(**case)
    # Only those added: someone already on the case who has since moved troop can stay.
    _check_in_troop(case["type"], case["troop"], added)
    row = await db_update_about_person_ids(
        case_id, update.about_person_ids, user.user_id, case["secrecy_level"], _about_change_note(added, removed)
    )
    return Case(**row)


@router.put(
    "/{case_id}/extra_access",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Replace a case's extra_access list",
    description="Whole-list replace, not a merge — send the complete list of member IDs to grant access.",
    responses={
        200: {"description": "The case with its extra_access list replaced."},
        403: {"description": "The caller is a grantee, not one of the case type's role holders."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
        422: {"description": "The case is secrecy level 4, which cannot have extra_access."},
    },
)
async def update_case_extra_access(
    case_id: int, update: ExtraAccessUpdate, case=Depends(_open_case), user: AuthUser = Depends(_require_case_user)
):
    if not _is_role_holder(user, case):
        # A grantee must not pass access on.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the case type's own roles may do this")
    _check_extra_access(case["secrecy_level"], update.extra_access)
    row = await db_update_case(case_id, "extra_access", update.extra_access)
    return Case(**row)


@router.put(
    "/{case_id}/assignee",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Set or clear a case's assignee",
    description=(
        "Single assignee, who must be one of `GET /cases/{case_id}/access`. Pass `assigned_to_id: null` to unassign."
    ),
    responses={
        200: {"description": "The case with its assignee updated."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
        422: {"description": "The assignee has no access to the case."},
    },
)
async def update_case_assignee(case_id: int, update: AssigneeUpdate, case=Depends(_open_case)):
    # Checked only here: an assignee who later loses access stays assigned until someone reassigns the case.
    if update.assigned_to_id is not None and update.assigned_to_id not in _members_with_access(case):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Member {update.assigned_to_id} has no access to this case",
        )
    row = await db_update_case(case_id, "assigned_to_id", update.assigned_to_id)
    return Case(**row)


@router.put(
    "/{case_id}/title",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Change a case's title",
    description="The title must not be empty.",
    responses={
        200: {"description": "The case with its new title."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
    },
)
async def update_case_title(case_id: int, update: TitleUpdate, case=Depends(_open_case)):
    row = await db_update_case(case_id, "title", update.title)
    return Case(**row)


@router.put(
    "/{case_id}/tags",
    response_model=Case,
    status_code=status.HTTP_200_OK,
    summary="Replace a case's tags",
    description="Whole-list replace, not a merge — send the complete list of tags the case should carry.",
    responses={
        200: {"description": "The case with its tags replaced."},
        404: {"description": "No case with this id that the caller can reach."},
        409: {"description": "The case is closed."},
    },
)
async def update_case_tags(case_id: int, update: TagsUpdate, case=Depends(_open_case)):
    row = await db_update_case(case_id, "tags", update.tags)
    return Case(**row)


@router.put(
    "/{case_id}/notes/{note_id}/tags",
    response_model=Note,
    status_code=status.HTTP_200_OK,
    summary="Replace a note's tags",
    description="Whole-list replace, not a merge — send the complete list of tags the note should carry.",
    responses={
        200: {"description": "The note with its tags replaced."},
        404: {"description": "No case or note with these ids that the caller may read."},
        409: {"description": "The case is closed."},
    },
)
async def update_note_tags(
    case_id: int,
    note_id: int,
    update: TagsUpdate,
    case=Depends(_open_case),
    user: AuthUser = Depends(_require_case_user),
):
    await _readable_note(case, note_id, user)
    row = await db_update_note_tags(case_id, note_id, update.tags)
    return (await _with_attachments([row]))[0]


@router.post(
    "/{case_id}/notes/{note_id}/attachments",
    response_model=Attachment,
    status_code=status.HTTP_201_CREATED,
    summary="Attach a picture to a note",
    description=(
        "Multipart upload of one JPEG, PNG or WebP picture in the field `file`, at most 20 MB, up to 10 per note. "
        "Only the note's author may attach, and only while the case is open. The picture is stored as a JPEG of "
        "at most 2048 pixels either way, with a thumbnail of at most 320, and without its EXIF data (location "
        "included)."
    ),
    responses={
        201: {"description": "The stored picture."},
        403: {"description": "The caller did not write this note."},
        404: {"description": "No case or note with these ids that the caller may read."},
        409: {"description": "The case is closed, or the note already has 10 pictures."},
        413: {"description": "Larger than 20 MB."},
        422: {"description": "Not a JPEG, PNG or WebP picture."},
    },
)
async def add_attachment(
    case_id: int,
    note_id: int,
    file: UploadFile,
    case=Depends(_open_case),
    user: AuthUser = Depends(_require_case_user),
):
    note = await _readable_note(case, note_id, user)
    if note["creator_id"] != user.user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the note's author may attach to it")
    data = await file.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Larger than 20 MB")
    if await db_count_attachments(note_id) >= 10:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A note can have at most 10 pictures")
    try:
        picture, thumbnail, width, height = await asyncio.to_thread(_process_picture, data)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Only JPEG, PNG and WebP pictures can be attached"
        )

    row = await db_insert_attachment(
        case_id, note_id, user.user_id, file.filename or "", width, height, picture, thumbnail
    )
    return Attachment(**row)


@router.get(
    "/{case_id}/notes/{note_id}/attachments/{attachment_id}",
    response_class=FileResponse,
    status_code=status.HTTP_200_OK,
    summary="Get a note's picture",
    description=(
        "The stored JPEG, or with `thumbnail=true` its thumbnail of at most 320 pixels either way. "
        "For whoever may read the note, also on a closed case. Not logged."
    ),
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "The picture or its thumbnail."},
        404: {"description": "No case, note or picture with these ids that the caller may read."},
    },
)
async def get_attachment(
    case_id: int,
    note_id: int,
    attachment_id: int,
    thumbnail: bool = False,
    case=Depends(_case),
    user: AuthUser = Depends(_require_case_user),
):
    await _readable_note(case, note_id, user)
    row = await db_get_attachment(note_id, attachment_id)
    path = ATTACHMENT_DIR / f"{attachment_id}{'.thumb' if thumbnail else ''}.jpg"
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")
    if not path.is_file():
        logger.error(f"Attachment {attachment_id} has a row but no file at {path}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")
    # A stored picture never changes, so the browser may keep it; `private`, as it is personal data.
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000, immutable"}
    )


@router.get(
    "/tags",
    response_model=list[str],
    status_code=status.HTTP_200_OK,
    summary="List all tags",
    description="The predefined tags and the distinct tags on any case or note the caller may read, alphabetically.",
    responses={200: {"description": "All tag names."}},
)
async def list_tags(user: AuthUser = Depends(_require_case_user)):
    cases = {row["id"]: row for row in await db_list_cases() if _reaches(user, row)}
    notes = await db_list_notes(list(cases))
    tags = set(SEED_TAGS)
    tags.update(tag for case in cases.values() for tag in case["tags"])
    tags.update(tag for note in notes if _may_read_note(user, cases[note["case_id"]], note) for tag in note["tags"])
    return sorted(tags)


@router.get(
    "/types",
    response_model=list[str],
    status_code=status.HTTP_200_OK,
    summary="List valid case types",
    description="The values `type` may take on `POST /cases` for this caller: the types their roles give them.",
    responses={200: {"description": "The caller's case types."}},
)
async def list_case_types(user: AuthUser = Depends(_require_case_user)):
    return _types_for(user)
