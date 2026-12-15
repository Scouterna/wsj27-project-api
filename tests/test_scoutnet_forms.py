"""scoutnet_forms.py mints each participant's roles once, at decode time.

`access_level` used to be stored on the participant record purely so roles.py
could turn it into a role on every request to GET /roles. It is now consumed
right where it is derived instead, and the resulting roles list is stored in
its place - so a participant record never carries `access_level` at all.
"""

import json

import pytest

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


def _decode_all(raws: list[dict], questions: dict | None = None) -> dict:
    project = ScoutnetProjectData(
        project_id=1,
        project_name="Test project",
        groups={},
        participants={"participants": {str(i): r for i, r in enumerate(raws)}, "labels": {"sex": {}}},
        questions={"questions": questions or {}},
    )
    cache = ProjectCache()
    scoutnet_forms_decoder([project], cache)
    return cache.projects[1].participants


def test_a_confirmed_registration_with_no_answers_is_decoded():
    """Scoutnet sends [] rather than {} for a registration with no answers."""
    partdata = _decode(_raw_participant(questions=[]))
    assert (partdata["member_type"], partdata["forms_data"]) == ("", {})


def test_one_registration_that_fails_is_left_out_and_logged(caplog):
    broken = _raw_participant(member_no=1000001, primary_membership_info=["not a dict"])
    participants = _decode_all([_raw_participant(), broken, _raw_participant(member_no=1000002)])
    assert list(participants) == [1000000, 1000002]
    assert "Participant decode failed - member 1000001 left out" in caplog.text


def test_a_template_entry_without_key_is_skipped(monkeypatch, tmp_path, caplog):
    from app import scoutnet_forms

    template = {"form": {"Grundläggande information": {"Samtycken": {"93961": {"label": "Fotografering"}}}}}
    (tmp_path / "template.json").write_text(json.dumps(template), encoding="utf-8")
    monkeypatch.setattr(scoutnet_forms, "TEMPLATE_FILE", tmp_path / "template.json")
    questions = {"93961": {"type": "boolean", "question": "Fotografering"}}
    partdata = _decode(_raw_participant(questions={"84942": "58000", "93961": "1"}), questions)
    assert partdata["contact_info"] == {}
    assert "question id 93961 has no key" in caplog.text


def test_many_failing_registrations_fail_the_refresh_instead_of_emptying_the_cache():
    """Something they share is wrong then; publishing the rest would replace a good cache with a gutted one."""
    broken = [_raw_participant(member_no=1000000 + i, primary_membership_info=["not a dict"]) for i in range(11)]
    with pytest.raises(RuntimeError, match="Decode failed for 11 registrations"):
        _decode_all([_raw_participant(member_no=2000000), *broken])
    with pytest.raises(RuntimeError, match="Decode failed for 1 registrations"):
        _decode_all(broken[:1])


def test_missing_sex_labels_fail_the_refresh():
    project = ScoutnetProjectData(
        project_id=1,
        project_name="Test project",
        groups={},
        participants={"participants": {"1": _raw_participant()}, "labels": {}},
        questions={"questions": {}},
    )
    with pytest.raises(KeyError):
        scoutnet_forms_decoder([project], ProjectCache())
