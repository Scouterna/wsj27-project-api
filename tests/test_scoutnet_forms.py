"""scoutnet_forms.py mints each participant's roles once, at decode time.

`access_level` used to be stored on the participant record purely so roles.py
could turn it into a role on every request to GET /roles. It is now consumed
right where it is derived instead, and the resulting roles list is stored in
its place - so a participant record never carries `access_level` at all.
"""

from app.scoutnet import ProjectCache, ScoutnetProjectData
from app.scoutnet_forms import scoutnet_forms_decoder


def _raw_participant(**overrides) -> dict:
    base = {
        "confirmed": True,
        "cancelled": False,
        "questions": {"90951": "64031"},  # Kontingentledning
        "member_no": 1000000,
        "date_of_birth": "2000-01-01",
        "sex": "1",
        "primary_membership_info": None,
        "primary_email": "cee@example.org",
        "contact_info": {},
        "first_name": "Cee",
        "last_name": "Cmt",
    }
    base.update(overrides)
    return base


def test_decoder_stores_minted_roles_instead_of_access_level():
    project = ScoutnetProjectData(
        project_id=1,
        project_name="Test project",
        groups={},
        participants={"participants": {"1": _raw_participant()}, "labels": {"sex": {}}},
        questions={"questions": {}},
    )
    cache = ProjectCache()

    scoutnet_forms_decoder([project], cache)

    partdata = cache.projects[1].participants[1000000]
    # No answer to 120008, so this member falls back to the plain wsj27:cmt
    # role - the same fallback roles_for_participant() applies to any CMT
    # member whose Funktion/Roll is not set yet.
    assert partdata["roles"] == ["wsj27:cmt"]
    assert "access_level" not in partdata


def test_decoder_merges_assigned_roles_into_the_record(monkeypatch):
    """`roles` is complete on its own; nothing downstream has to merge again."""
    import json

    from app import scoutnet_db

    monkeypatch.setattr(scoutnet_db.settings, "SCOUTNET_DB_HMAC_KEY", "")
    access = "wsj27:access:Hälsa plus intern information"
    stored = json.dumps({"v": 1, "d": {"roles": [access]}})
    raw = _raw_participant(questions={"90951": "64031", scoutnet_db.QUESTION_IDS["Kontingentledning"]: stored})
    project = ScoutnetProjectData(
        project_id=1,
        project_name="Test project",
        groups={},
        participants={"participants": {"1": raw}, "labels": {"sex": {}}},
        questions={"questions": {}},
    )
    cache = ProjectCache()

    scoutnet_forms_decoder([project], cache)

    partdata = cache.projects[1].participants[1000000]
    assert partdata["roles"] == sorted(["wsj27:cmt", access])
    assert partdata[scoutnet_db.FIELD] == {"roles": [access]}


def _decode(raw: dict, questions: dict | None = None) -> dict:
    project = ScoutnetProjectData(
        project_id=1,
        project_name="Test project",
        groups={},
        participants={"participants": {"1": raw}, "labels": {"sex": {}}},
        questions={"questions": questions or {}},
    )
    cache = ProjectCache()
    scoutnet_forms_decoder([project], cache)
    return cache.projects[1].participants[raw["member_no"]]


def test_an_ist_members_avdelning_is_their_patrol_not_a_troop():
    # An IST "avdelning" is a group of adults with no troop leaders, numbered
    # on its own, so it must never put them in the participant troop 17.
    partdata = _decode(_raw_participant(questions={"84942": "57999", "88168": "17"}))
    assert (partdata["troop"], partdata["patrol"]) == ("", "17")


def test_cmt_gets_no_troop():
    assert _decode(_raw_participant(questions={"90951": "64031", "88168": "17", "107592": "18"}))["troop"] == ""


def test_cmt_funktion_and_roll_are_read_from_question_120008():
    raw = _raw_participant(questions={"90951": "64031", "120008": "Support | Hälsa PL"})
    assert _decode(raw)["roles"] == ["wsj27:cmt:support:halsa"]


def test_troop_is_read_from_the_member_types_own_question():
    deltagare = _raw_participant(questions={"84942": "58000", "88168": "17", "107592": "18"})
    leader = _raw_participant(questions={"90951": "62319", "88168": "17", "107592": "18"})
    assert _decode(deltagare)["troop"] == "17"
    assert _decode(leader)["troop"] == "18"


def test_patrol_is_read_from_patrull():
    deltagare = _raw_participant(questions={"84942": "58000", "88168": "17", "120104": "Älgen"})
    ist = _raw_participant(questions={"84942": "57999", "88168": "4", "120104": "IST 12"})
    assert _decode(deltagare)["patrol"] == "Älgen"
    assert _decode(ist)["patrol"] == "IST 12"


def test_ist_without_patrull_keep_their_avdelning_as_patrol():
    raw = _raw_participant(questions={"84942": "57999", "88168": "4"})
    assert _decode(raw)["patrol"] == "4"


def test_a_deltagares_avdelning_is_never_their_patrol():
    raw = _raw_participant(questions={"84942": "58000", "88168": "17"})
    assert _decode(raw)["patrol"] == ""


def test_photo_consent_is_contact_info_from_either_form():
    checkbox = {"type": "boolean", "choices": {"1": {"option": "checked"}, "0": {"option": "unchecked"}}}
    questions = {
        "93961": {**checkbox, "question": "Jag samtycker till publicering av bilder på mitt barn"},
        "93216": {**checkbox, "question": "Fotografering"},
    }
    deltagare = _raw_participant(questions={"84942": "58000", "93961": "1"})
    leader = _raw_participant(questions={"90951": "62319", "93216": "0"})
    unanswered = _raw_participant(questions={"84942": "58000"})
    assert _decode(deltagare, questions)["contact_info"]["Samtycken"] == {"photoConsent": "Ja"}
    assert _decode(leader, questions)["contact_info"]["Samtycken"] == {"photoConsent": "Nej"}
    assert "Samtycken" not in _decode(unanswered, questions)["contact_info"]
    assert "Samtycken" not in str(_decode(deltagare, questions)["forms_data"])


def test_a_choice_question_without_choices_does_not_stop_the_decoder(caplog):
    """Scoutnet sent one on 2026-12-15, and every pod crashed at startup."""
    questions = {"93961": {"type": "choice", "question": "Jag samtycker till publicering av bilder på mitt barn"}}
    deltagare = _raw_participant(questions={"84942": "58000", "93961": "1"})
    assert "Samtycken" not in _decode(deltagare, questions)["contact_info"]
    assert "93961 (Jag samtycker till publicering" in caplog.text
