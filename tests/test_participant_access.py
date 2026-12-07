"""The participant access policy, and the endpoints that enforce it.

Two halves. The first exercises `_troop_access` directly: it is a pure function
of a caller's roles and a troop, so the rules can be stated as a table without a
request or the Scoutnet cache anywhere near them. The second drives the real
endpoints, because a policy that is right but applied in the wrong order — or
after the record has already been handed out — is still a leak.

The cases worth writing are the ones where a plausible implementation gives away
too much: an Avdelningsledare with an access role reaching past their own troop,
a caller learning that a record exists by being refused differently, and a
"basic" response quietly emptying the cache for the caller entitled to "full".
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.authenctication import AuthUser, require_auth_user
from app.participants import BASIC_ACCESS, FULL_ACCESS, NO_ACCESS, _troop_access

LEADER_18 = "wsj27:al:18"
LEADER_19 = "wsj27:al:19"
CMT_PROGRAM = "wsj27:cmt:program:medlem"
CMT_HEALTH = "wsj27:cmt:support:halsa"
HEALTH_ACCESS = "wsj27:legacy-access:Hälsa plus intern information"


def _user(*roles: str) -> AuthUser:
    return AuthUser(
        name="Test User",
        preferred_username="1234567@scoutnet",
        given_name="Test",
        family_name="User",
        member_no="1234567",
        roles=list(roles),
    )


# --- The policy ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "troop", "expected"),
    [
        # Avdelningsledare: everything about their own troop, nothing anywhere else.
        ([LEADER_18], "18", FULL_ACCESS),
        ([LEADER_18], "19", NO_ACCESS),
        ([LEADER_18], None, NO_ACCESS),  # a member-type listing is nobody's troop
        (["wsj27:al:18", "wsj27:al:19"], "19", FULL_ACCESS),  # two troops, both theirs
        # Kontingentledning: the whole contingent, health only when granted.
        ([CMT_PROGRAM], "18", BASIC_ACCESS),
        ([CMT_PROGRAM], None, BASIC_ACCESS),
        (["wsj27:cmt"], "18", BASIC_ACCESS),  # Funktion/Roll not set yet
        ([CMT_HEALTH], "18", FULL_ACCESS),
        ([CMT_PROGRAM, HEALTH_ACCESS], "18", FULL_ACCESS),  # health by access role
        # Neither group.
        ([], "18", NO_ACCESS),
        (["wsj27:bulkread"], "18", NO_ACCESS),  # a service account is not a person
    ],
)
def test__troop_access(roles, troop, expected):
    assert _troop_access(_user(*roles), troop) == expected


def test_a_leaders_access_role_does_not_reach_past_their_troop():
    """The rule that is easiest to get wrong, stated on its own.

    Health authorisation says *how much* of someone a caller may see, never
    *who*. A leader who holds it still sees only their own troop — if the two
    were ORed together instead of layered, this would come back FULL.
    """
    leader = _user(LEADER_18, HEALTH_ACCESS)
    assert _troop_access(leader, "18") == FULL_ACCESS
    assert _troop_access(leader, "19") == NO_ACCESS


def test_leader_and_cmt_grants_add_up():
    """Someone can be both, and then each rule applies where it applies."""
    both = _user(LEADER_18, CMT_PROGRAM)
    assert _troop_access(both, "18") == FULL_ACCESS  # own troop, as a leader
    assert _troop_access(both, "19") == BASIC_ACCESS  # everyone else, as CMT


def test_a_troopless_leader_role_grants_no_troop():
    """`wsj27:al` with no troop names no troop, and must not read as all of them."""
    assert _troop_access(_user("wsj27:al"), "18") == NO_ACCESS


@pytest.mark.parametrize("held", ["wsj27:alx:18", "wsj27:al:181"])
def test_string_prefixes_do_not_grant_a_troop(held):
    """Both of these pass a startswith() check against troop 18 and must not match."""
    assert _troop_access(_user(held), "18") == NO_ACCESS


def test_a_participant_with_no_troop_is_reachable_only_contingent_wide():
    """CMT and IST records carry no troop number, and an empty troop is not a scope.

    The individual endpoint passes the participant's own `troop` field straight
    in, so this is the value it hands over for them. An empty string must not
    match a leader role that carries no troop either.
    """
    assert _troop_access(_user(LEADER_18), "") == NO_ACCESS
    assert _troop_access(_user("wsj27:al"), "") == NO_ACCESS
    assert _troop_access(_user(CMT_PROGRAM), "") == BASIC_ACCESS


# --- The role strings, against what roles.py mints ----------------------------


def test_the_cmt_health_role_is_what_roles_py_would_mint():
    """`wsj27:cmt:support:halsa` is a literal here but built there, from Scoutnet.

    The Funktion/Roll segments are slugified — "Hälsa" loses its accent — while
    the access role beside it keeps its Swedish sentence verbatim. Getting that
    asymmetry wrong either way silently locks out the Support health people, so
    mint the role the way roles.py does and compare.
    """
    from app.participants import HEALTH_ROLES
    from app.roles import ROLE_CMT, ROLE_NAMESPACE, _slug

    assert f"{ROLE_NAMESPACE}:{ROLE_CMT}:{_slug('Support')}:{_slug('Hälsa')}" in HEALTH_ROLES


def test_the_health_access_role_is_what_roles_py_would_mint():
    from app.roles import roles_for_participant

    minted = roles_for_participant(
        {"member_type": "Kontingentledning", "member_no": 0, "access_level": "Hälsa plus intern information"}
    )
    assert _troop_access(_user(*minted), "18") == FULL_ACCESS


def test_a_plain_participants_minted_roles_grant_nothing():
    from app.roles import roles_for_participant

    minted = roles_for_participant({"member_type": "Deltagare", "troop": "18", "access_level": "Ingen"})
    assert _troop_access(_user(*minted), "18") == NO_ACCESS


# --- The endpoints ------------------------------------------------------------

# Two participants in different troops, plus a CMT member with no troop. Health
# answers live in forms_data, which is the field the levels are about.
PARTICIPANTS = {
    1000018: {
        "member_no": 1000018,
        "name": "Ada Troop18",
        "troop": "18",
        "member_type": "Deltagare",
        "email": "ada@example.org",
        "contact_info": {"Anhörig": "Ada's mum"},
        "forms_data": {"Hälsa": {"Allergier": "Nötter"}},
    },
    1000019: {
        "member_no": 1000019,
        "name": "Bo Troop19",
        "troop": "19",
        "member_type": "Deltagare",
        "email": "bo@example.org",
        "contact_info": {"Anhörig": "Bo's dad"},
        "forms_data": {"Hälsa": {"Allergier": "Inga"}},
    },
    1000180: {
        "member_no": 1000180,
        "name": "Dag Ledare18",
        "troop": "18",
        "member_type": "Avdelningsledare",
        "email": "dag@example.org",
        "contact_info": {"Anhörig": "Dag's wife"},
        "forms_data": {"Hälsa": {"Allergier": "Skaldjur"}},
    },
    # IST patrol 18 - a group of adults numbered on its own, no troop and
    # nothing to do with troop 18 or Dag, its leader.
    1000918: {
        "member_no": 1000918,
        "name": "Ivo Ist",
        "troop": "",
        "patrol": "18",
        "member_type": "IST",
        "email": "ivo@example.org",
        "contact_info": {"Anhörig": "Ivo's sister"},
        "forms_data": {"Hälsa": {"Allergier": "Gluten"}},
    },
    1000000: {
        "member_no": 1000000,
        "name": "Cee Cmt",
        "troop": "",
        "member_type": "Kontingentledning",
        "email": "cee@example.org",
        "contact_info": {"Anhörig": "Cee's partner"},
        "forms_data": {"Hälsa": {"Allergier": "Inga"}},
    },
}


class _FakeProject:
    def __init__(self, participants):
        self.participants = participants


@pytest.fixture
def client(monkeypatch):
    """A TestClient whose caller is set per-test by `client.as_user(...)`.

    The participant cache is replaced with a deep copy of PARTICIPANTS, so a
    test that mutates it — which is the bug one of these tests is here to catch
    — cannot reach the next test.
    """
    import copy

    from app import participants as participants_module
    from app import roles as roles_module
    from app.main import app

    project = _FakeProject(copy.deepcopy(PARTICIPANTS))
    monkeypatch.setattr(participants_module, "get_single_project", lambda: project)
    monkeypatch.setattr(roles_module, "get_single_project", lambda: project)
    # The last-seen table, as member_no -> time. Tests that care fill it in.
    last_seen = {}

    async def _fake_list_last_seen(member_nos):
        return {m: last_seen[m] for m in member_nos if m in last_seen}

    monkeypatch.setattr(participants_module, "db_list_last_seen", _fake_list_last_seen)

    test_client = TestClient(app)

    def as_user(*roles: str):
        app.dependency_overrides[require_auth_user] = lambda: _user(*roles)
        return test_client

    test_client.as_user = as_user
    test_client.project = project
    test_client.last_seen = last_seen
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()


def _by_name(response):
    return {p["name"]: p for p in response.json()}


def test_leader_reads_their_own_troop_in_full(client):
    response = client.as_user(LEADER_18).get("/participants/troopinfo/18?infolevel=full")
    assert response.status_code == 200
    assert _by_name(response)["Ada Troop18"]["forms_data"]


@pytest.mark.parametrize("infolevel", ["name", "basic", "full"])
def test_leader_gets_nothing_from_another_troop(client, infolevel):
    """Not even a name: a 404 at every level, so no level confirms who is there."""
    response = client.as_user(LEADER_18).get(f"/participants/troopinfo/19?infolevel={infolevel}")
    assert response.status_code == 404


def test_an_unauthorised_troop_looks_exactly_like_a_missing_one(client):
    """The refusal must not be a lookup oracle.

    Troop 19 exists and troop 77 does not; a leader of troop 18 has to get the
    same answer for both, body included, or they can map the contingent by
    reading the difference.
    """
    leader = client.as_user(LEADER_18)
    exists = leader.get("/participants/troopinfo/19")
    missing = leader.get("/participants/troopinfo/77")
    assert exists.status_code == missing.status_code == 404
    assert exists.json() == missing.json()


def test_cmt_without_health_is_refused_full_rather_than_downgraded(client):
    """A 403, not a 200 carrying basic data.

    Downgrading silently would leave a client unable to tell "no health answers
    recorded" from "you may not see them" — and the second is a very different
    thing to show a user.
    """
    response = client.as_user(CMT_PROGRAM).get("/participants/troopinfo/18?infolevel=full")
    assert response.status_code == 403


def test_cmt_without_health_reads_basic_everywhere(client):
    response = client.as_user(CMT_PROGRAM).get("/participants/troopinfo/19?infolevel=basic")
    assert response.status_code == 200
    assert response.json()[0]["name"] == "Bo Troop19"
    assert "forms_data" not in response.json()[0]
    assert response.json()[0]["email"] == "bo@example.org"  # basic still carries contact details


def test_cmt_with_health_reads_full_everywhere(client):
    response = client.as_user(CMT_HEALTH).get("/participants/troopinfo/19?infolevel=full")
    assert response.status_code == 200
    assert response.json()[0]["forms_data"]


def test_member_type_listing_is_cmt_only(client):
    assert client.as_user(CMT_PROGRAM).get("/participants/troopinfo/cmt").status_code == 200
    assert client.as_user(LEADER_18).get("/participants/troopinfo/cmt").status_code == 404


def test_cmt_reads_every_participant_in_one_request(client):
    response = client.as_user(CMT_PROGRAM).get("/participants/troopinfo")
    assert response.status_code == 200
    assert set(_by_name(response)) == {p["name"] for p in PARTICIPANTS.values()}


@pytest.mark.parametrize("roles", [[LEADER_18], [LEADER_18, HEALTH_ACCESS], []])
def test_the_whole_contingent_is_cmt_only(client, roles):
    """A leader's troop is not the contingent: the same 404 as a troop that is not theirs."""
    response = client.as_user(*roles).get("/participants/troopinfo")
    assert response.status_code == 404
    assert response.json() == client.as_user(*roles).get("/participants/troopinfo/77").json()


def test_the_whole_contingent_keeps_the_levels_and_withheld_fields(client):
    assert client.as_user(CMT_PROGRAM).get("/participants/troopinfo?infolevel=full").status_code == 403

    basic = _by_name(client.as_user(CMT_PROGRAM).get("/participants/troopinfo?infolevel=basic"))
    assert "forms_data" not in basic["Ada Troop18"]
    assert "contact_info" not in basic["Dag Ledare18"]  # a leader's own details

    full = _by_name(client.as_user(CMT_HEALTH).get("/participants/troopinfo?infolevel=full"))
    assert full["Ada Troop18"]["forms_data"]
    assert full["Dag Ledare18"]["contact_info"]
    assert "forms_data" not in full["Cee Cmt"]  # Kontingentledning's own answers
    assert client.project.participants[1000018]["forms_data"], "the cached record was mutated"


def test_basic_does_not_strip_the_cache_for_the_next_caller(client):
    """The regression this refactor exists for.

    The endpoint used to pop "forms_data" out of the shared cache entry, so the
    first basic request deleted that participant's health answers for everyone
    until the next Scoutnet refresh. Ask basic first, then full, and the health
    data still has to be there.
    """
    assert client.as_user(CMT_HEALTH).get("/participants/troopinfo/18?infolevel=basic").status_code == 200
    assert client.project.participants[1000018]["forms_data"], "the cached record was mutated"

    full = client.as_user(CMT_HEALTH).get("/participants/troopinfo/18?infolevel=full")
    assert full.json()[0]["forms_data"]


def test_individual_follows_the_participants_own_troop(client):
    leader = client.as_user(LEADER_18)
    assert leader.get("/participants/individual/1000018?infolevel=full").status_code == 200
    assert leader.get("/participants/individual/1000019?infolevel=full").status_code == 404


def test_individual_hides_existence_from_an_unauthorised_caller(client):
    """Member 1000019 exists and 9999999 does not; a leader of 18 sees no difference."""
    leader = client.as_user(LEADER_18)
    exists = leader.get("/participants/individual/1000019")
    missing = leader.get("/participants/individual/9999999")
    assert exists.status_code == missing.status_code == 404
    assert exists.json() == missing.json()


def test_individual_refuses_full_without_health(client):
    response = client.as_user(CMT_PROGRAM).get("/participants/individual/1000018?infolevel=full")
    assert response.status_code == 403


def test_individual_name_level_needs_basic_access(client):
    """A young participant's name is participant data: no access to them is a 404, not a name."""
    assert client.as_user(CMT_PROGRAM).get("/participants/individual/1000018?infolevel=name").json() == {
        "name": "Ada Troop18"
    }
    assert client.as_user(LEADER_18).get("/participants/individual/1000019?infolevel=name").status_code == 404


def test_individual_basic_does_not_mutate_the_cache(client):
    assert client.as_user(CMT_HEALTH).get("/participants/individual/1000018?infolevel=basic").status_code == 200
    assert client.project.participants[1000018]["forms_data"], "the cached record was mutated"


# --- Leaders' own details are not troop business ------------------------------


@pytest.mark.parametrize("infolevel", ["basic", "full"])
def test_a_leader_sees_fellow_leaders_without_contact_or_health_data(client, infolevel):
    """The young people in full, the other adults in the troop stripped back.

    Both rows come out of the same request, so this is also the case a
    per-request decision would get wrong: the caller's grant is the same for
    both, and only the participant's own member_type separates them.
    """
    response = client.as_user(LEADER_18).get(f"/participants/troopinfo/18?infolevel={infolevel}")
    assert response.status_code == 200
    rows = _by_name(response)

    assert rows["Dag Ledare18"]["member_type"] == "Avdelningsledare"
    assert "contact_info" not in rows["Dag Ledare18"]
    assert "forms_data" not in rows["Dag Ledare18"]
    # Still a real record otherwise — this strips two leaves, it does not hide him.
    assert rows["Dag Ledare18"]["email"] == "dag@example.org"

    assert rows["Ada Troop18"]["contact_info"]
    assert ("forms_data" in rows["Ada Troop18"]) is (infolevel == "full")


def test_a_leader_reading_a_fellow_leader_individually_is_stripped_too(client):
    """Not just filtered out of listings — the single-record route strips as well."""
    response = client.as_user(LEADER_18).get("/participants/individual/1000180?infolevel=full")
    assert response.status_code == 200
    assert "contact_info" not in response.json()
    assert "forms_data" not in response.json()


def test_cmt_with_health_does_see_a_leaders_details(client):
    """The one caller the rule lets through, by both routes."""
    cmt = client.as_user(CMT_HEALTH)
    listed = _by_name(cmt.get("/participants/troopinfo/18?infolevel=full"))["Dag Ledare18"]
    assert listed["contact_info"] and listed["forms_data"]

    single = cmt.get("/participants/individual/1000180?infolevel=full").json()
    assert single["contact_info"] and single["forms_data"]


def test_cmt_without_health_sees_no_leader_contact_details(client):
    """Basic access to a leader is less than basic access to a participant.

    contact_info rides along with "basic" for everyone else, so this is the row
    where the rule actually costs a CMT member something they otherwise have.
    """
    rows = _by_name(client.as_user(CMT_PROGRAM).get("/participants/troopinfo/18?infolevel=basic"))
    assert "contact_info" not in rows["Dag Ledare18"]
    assert rows["Ada Troop18"]["contact_info"]


def test_being_a_leader_of_the_troop_does_not_unlock_leader_details(client):
    """A leader who also holds the health access role still gets nothing extra.

    This is the check that would pass wrongly if the flag were computed from the
    troop being read rather than from the contingent-wide grant: the caller has
    FULL over troop 18, and must still not have it over the adults in it.
    """
    response = client.as_user(LEADER_18, HEALTH_ACCESS).get("/participants/troopinfo/18?infolevel=full")
    rows = _by_name(response)
    assert rows["Ada Troop18"]["forms_data"]  # health role does work, for the young people
    assert "forms_data" not in rows["Dag Ledare18"]
    assert "contact_info" not in rows["Dag Ledare18"]


def test_a_leaders_own_record_is_stripped_like_any_other_leaders(client):
    """No self-exception: "who is asking" is not part of this rule.

    Dag reading himself gets the same stripped record his colleague does. Worth
    stating because it is the one case where the rule reads oddly — say so here
    rather than let it look like an oversight.
    """
    dag = client.as_user(LEADER_18)  # member_no 1234567 in the fixture, but the rule ignores that
    response = dag.get("/participants/individual/1000180?infolevel=full")
    assert "contact_info" not in response.json()


def test_a_leaders_name_level_is_unaffected(client):
    """ "name" never carried either field, so there is nothing for the rule to take."""
    rows = _by_name(client.as_user(LEADER_18).get("/participants/troopinfo/18?infolevel=name"))
    assert rows["Dag Ledare18"] == {"member_no": 1000180, "name": "Dag Ledare18"}


# --- Adults' names are open to every leader and CMT member (#22) --------------
#
# So a case shared with a leader can name the CMT members and the leaders from
# other troops on it. The name only: every other level, and every young
# participant, still follows the troop rules above.


@pytest.mark.parametrize(("member_no", "name"), [(1000180, "Dag Ledare18"), (1000000, "Cee Cmt")])
def test_a_leader_reads_any_adults_name(client, member_no, name):
    response = client.as_user(LEADER_19).get(f"/participants/individual/{member_no}?infolevel=name")
    assert response.status_code == 200
    assert response.json() == {"name": name}


@pytest.mark.parametrize("infolevel", ["basic", "full"])
def test_an_adult_outside_the_troop_is_still_a_name_and_nothing_more(client, infolevel):
    """Any level past the name looks exactly like a missing record, as before."""
    leader = client.as_user(LEADER_19)
    exists = leader.get(f"/participants/individual/1000180?infolevel={infolevel}")
    missing = leader.get(f"/participants/individual/9999999?infolevel={infolevel}")
    assert exists.status_code == missing.status_code == 404
    assert exists.json() == missing.json()


@pytest.mark.parametrize(("listing", "names"), [("al", {"Dag Ledare18"}), ("cmt", {"Cee Cmt"})])
def test_a_leader_lists_the_adults_by_name(client, listing, names):
    response = client.as_user(LEADER_19).get(f"/participants/troopinfo/{listing}?infolevel=name")
    assert response.status_code == 200
    assert set(_by_name(response)) == names
    assert all(set(row) == {"member_no", "name"} for row in response.json())


def test_the_ist_listing_stays_cmt_only(client):
    assert client.as_user(LEADER_19).get("/participants/troopinfo/ist?infolevel=name").status_code == 404


@pytest.mark.parametrize("roles", [(), ("wsj27:bulkread",), ("wsj27:al",)])
def test_adults_names_need_a_troop_or_cmt(client, roles):
    """A service account, or a leader role naming no troop, is not a leader or CMT member."""
    caller = client.as_user(*roles)
    assert caller.get("/participants/individual/1000180?infolevel=name").status_code == 404
    assert caller.get("/participants/troopinfo/al?infolevel=name").status_code == 404


# --- Kontingentledning's own health answers -----------------------------------
#
# A narrower rule than the leaders' one above: it drops forms_data only, and the
# one role that unlocks it is given by hand. Both health roles pass every other
# health check in this file and must not pass this one (#45).

CMT_HEALTH_INFO = "wsj27:access:cmt-health-info"
CMT_HEALTH_CALLERS = [(CMT_HEALTH,), (CMT_PROGRAM, HEALTH_ACCESS)]


@pytest.mark.parametrize("roles", CMT_HEALTH_CALLERS)
@pytest.mark.parametrize("infolevel", ["basic", "full"])
def test_cmt_health_answers_are_withheld(client, infolevel, roles):
    response = client.as_user(*roles).get(f"/participants/troopinfo/cmt?infolevel={infolevel}")
    assert response.status_code == 200
    row = _by_name(response)["Cee Cmt"]
    assert "forms_data" not in row
    # Only that one field: the rest of the record is as full as the level allows.
    assert row["contact_info"] and row["email"] == "cee@example.org"


@pytest.mark.parametrize("roles", CMT_HEALTH_CALLERS)
def test_cmt_health_answers_reach_the_cmt_health_info_role(client, roles):
    response = client.as_user(*roles, CMT_HEALTH_INFO).get("/participants/troopinfo/cmt?infolevel=full")
    assert response.status_code == 200
    assert _by_name(response)["Cee Cmt"]["forms_data"]


def test_the_cmt_health_info_role_does_not_grant_full_on_its_own(client):
    """`infolevel=full` still needs a health role; this one only lifts the CMT withhold."""
    response = client.as_user(CMT_PROGRAM, CMT_HEALTH_INFO).get("/participants/troopinfo/cmt?infolevel=full")
    assert response.status_code == 403


def test_the_cmt_health_info_role_keeps_basic_without_health_answers(client):
    response = client.as_user(CMT_PROGRAM, CMT_HEALTH_INFO).get("/participants/troopinfo/cmt?infolevel=basic")
    assert response.status_code == 200
    assert "forms_data" not in _by_name(response)["Cee Cmt"]


@pytest.mark.parametrize("roles", CMT_HEALTH_CALLERS)
def test_individual_withholds_cmt_health_answers_too(client, roles):
    """Silently — a 200 with the field gone, not a 403, as for a leader's record."""
    response = client.as_user(*roles).get("/participants/individual/1000000?infolevel=full")
    assert response.status_code == 200
    assert "forms_data" not in response.json()


def test_withholding_cmt_health_answers_does_not_mutate_the_cache(client):
    assert client.as_user(CMT_HEALTH).get("/participants/individual/1000000?infolevel=full").status_code == 200
    assert client.project.participants[1000000]["forms_data"], "the cached record was mutated"


def test_the_cmt_rule_leaves_everyone_elses_health_answers_alone(client):
    """It is keyed on the participant's member_type, not on the caller's roles."""
    response = client.as_user(CMT_HEALTH).get("/participants/troopinfo/18?infolevel=full")
    rows = _by_name(response)
    assert rows["Ada Troop18"]["forms_data"]
    assert rows["Dag Ledare18"]["forms_data"]  # an Avdelningsledare, unlocked by the health role


def test_the_internal_information_role_keeps_its_other_grants(client):
    """The form's grant no longer reaches CMT's answers, but it still grants "full".

    Campfire treats its holders as health readers, so dropping it from
    HEALTH_ROLES would turn their requests into 403s. That waits for #44.
    """
    response = client.as_user(CMT_PROGRAM, HEALTH_ACCESS).get("/participants/troopinfo/18?infolevel=full")
    assert response.status_code == 200  # a 403 here means the role stopped granting "full"
    assert _by_name(response)["Ada Troop18"]["forms_data"]


# --- Writing this app's own values -------------------------------------------
#
# Two endpoints with their own rules: a patrol belongs to the troop's own
# leader, a role is Kontingentledning's decision. The role route lives in
# roles.py but shares the URL prefix, so it is driven from here too.

ACCESS_ROLE = "wsj27:access:Hälsa plus intern information"


@pytest.fixture
def writes(monkeypatch):
    """Record scoutnet_db writes instead of sending them to Scoutnet."""
    from app import scoutnet_db

    sent = []

    async def _fake_set_values(member_no, values):
        sent.append((member_no, values))
        return {k: v for k, v in values.items() if v is not None}

    monkeypatch.setattr(scoutnet_db, "set_values", _fake_set_values)
    return sent


@pytest.fixture
def patrol_writes(monkeypatch):
    """Records each Scoutnet write instead of sending it."""
    from app import participants as participants_module

    sent = []

    async def fake_set_answer(member_no, question_id, value):
        sent.append((member_no, question_id, value))

    monkeypatch.setattr(participants_module, "set_answer", fake_set_answer)
    return sent


def test_leader_sets_a_patrol_in_their_own_troop(client, patrol_writes):
    response = client.as_user(LEADER_18).post("/participants/1000018/patrol", json={"patrol": " Älgen "})
    assert response.status_code == 200
    assert response.json() == {"member_no": 1000018, "patrol": "Älgen"}
    assert patrol_writes == [(1000018, "120104", "Älgen")]
    assert client.project.participants[1000018]["patrol"] == "Älgen"


def test_clearing_a_patrol_writes_an_empty_answer(client, patrol_writes):
    response = client.as_user(LEADER_18).post("/participants/1000018/patrol", json={"patrol": None})
    assert response.status_code == 200
    assert patrol_writes == [(1000018, "120104", "")]


@pytest.mark.parametrize(
    ("roles", "member_no"),
    [
        ((LEADER_18,), 1000019),  # another troop
        ((LEADER_18,), 1000180),  # a fellow leader, not a Deltagare
        ((CMT_HEALTH,), 1000018),  # the CMT reads everyone but sets no patrols
        ((LEADER_18,), 9999999),  # nobody
    ],
)
def test_nobody_else_sets_a_patrol(client, patrol_writes, roles, member_no):
    response = client.as_user(*roles).post(f"/participants/{member_no}/patrol", json={"patrol": "Älgen"})
    assert response.status_code == 404
    assert patrol_writes == []


def test_a_failed_scoutnet_write_leaves_the_patrol_as_it_was(client, monkeypatch):
    from app import participants as participants_module
    from app.scoutnet import ScoutnetRequestError

    async def failing_set_answer(member_no, question_id, value):
        raise ScoutnetRequestError("Scoutnet rejected the write")

    monkeypatch.setattr(participants_module, "set_answer", failing_set_answer)
    client.project.participants[1000018]["patrol"] = "Björnen"
    response = client.as_user(LEADER_18).post("/participants/1000018/patrol", json={"patrol": "Älgen"})
    assert response.status_code == 502
    assert client.project.participants[1000018]["patrol"] == "Björnen"


def test_cmt_sets_roles(client, writes):
    response = client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": [ACCESS_ROLE]})

    assert response.status_code == 200
    assert writes == [(1000018, {"roles": [ACCESS_ROLE]})]


def test_an_empty_list_clears_the_roles(client, writes):
    """Removal is "leave it out", since the whole list is sent every time."""
    client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": []})
    assert writes == [(1000018, {"roles": None})]


def test_set_roles_updates_the_record_without_waiting_for_a_refresh(client, writes):
    """Minted roles are kept, the previous assignment is replaced."""
    from app import roles as roles_module

    record = roles_module.get_single_project().participants[1000018]
    record["roles"] = ["wsj27:al:18", "wsj27:access:old"]

    client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": [ACCESS_ROLE]})
    assert record["roles"] == sorted(["wsj27:al:18", ACCESS_ROLE])

    client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": []})
    assert record["roles"] == ["wsj27:al:18"]


def test_a_failed_role_write_leaves_the_record_alone(client, monkeypatch):
    """The record must not claim a role Scoutnet never stored."""
    from app import roles as roles_module
    from app import scoutnet_db

    async def _boom(member_no, values):
        raise scoutnet_db.ScoutnetDbError("Scoutnet rejected the write")

    monkeypatch.setattr(scoutnet_db, "set_values", _boom)
    record = roles_module.get_single_project().participants[1000018]
    before = record.get("roles")

    client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": [ACCESS_ROLE]})
    assert record.get("roles") == before


@pytest.mark.parametrize("member", [1000018, 1000019], ids=["own-troop", "other-troop"])
def test_only_cmt_may_set_roles(client, writes, member):
    response = client.as_user(LEADER_18).post(f"/participants/{member}/role", json={"roles": [ACCESS_ROLE]})

    assert response.status_code == 403
    assert writes == []


@pytest.mark.parametrize(
    "role",
    ["wsj27:al:18", "wsj27:cmt:admin", "wsj27:accessx:sneaky", "admin"],
    ids=["troop-role", "cmt-role", "near-miss-prefix", "junk"],
)
def test_roles_outside_the_scoutnet_db_namespace_are_refused(client, writes, role):
    """Refused where the caller can see it, rather than dropped silently later.

    Only `wsj27:access:` can be taken back by a later write, so granting
    anything else would make it permanent by accident.
    """
    response = client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": [role]})

    assert response.status_code == 422
    assert writes == []


def test_a_write_to_a_member_who_does_not_exist_is_a_404(client, writes):
    response = client.as_user(CMT_PROGRAM).post("/participants/9999999/role", json={"roles": []})

    assert response.status_code == 404
    assert writes == []


def test_a_scoutnet_failure_is_reported_as_a_bad_gateway(client, monkeypatch):
    """The fault is upstream, so it must not read as a bug in this API."""
    from app import scoutnet_db

    async def _boom(member_no, values):
        raise scoutnet_db.ScoutnetDbError("Scoutnet rejected the write")

    monkeypatch.setattr(scoutnet_db, "set_values", _boom)

    response = client.as_user(CMT_PROGRAM).post("/participants/1000018/role", json={"roles": []})

    assert response.status_code == 502


# --- IST patrols --------------------------------------------------------------
#
# An IST member's Avdelning answer is their patrol, never a troop, so a leader
# of the participant troop with the same number must not reach them.


def test_an_ist_patrol_does_not_join_the_troop_with_its_number(client):
    rows = _by_name(client.as_user(LEADER_18).get("/participants/troopinfo/18"))
    assert "Ivo Ist" not in rows
    assert client.as_user(LEADER_18).get("/participants/individual/1000918").status_code == 404


def test_a_leader_cannot_set_the_patrol_of_an_ist_member(client, patrol_writes):
    response = client.as_user(LEADER_18).post("/participants/1000918/patrol", json={"patrol": "Falken"})
    assert response.status_code == 404
    assert patrol_writes == []


def test_the_ist_listing_carries_their_patrol(client):
    rows = _by_name(client.as_user(CMT_PROGRAM).get("/participants/troopinfo/ist"))
    assert rows["Ivo Ist"]["patrol"] == "18"


# --- Last seen (#48) -----------------------------------------------------------

SEEN = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)


def test_last_seen_comes_with_basic_and_full_and_is_null_for_the_never_seen(client):
    client.last_seen[1000018] = SEEN
    for infolevel in ("basic", "full"):
        rows = _by_name(client.as_user(LEADER_18).get(f"/participants/troopinfo/18?infolevel={infolevel}"))
        assert datetime.fromisoformat(rows["Ada Troop18"]["last_seen"]) == SEEN
        assert rows["Dag Ledare18"]["last_seen"] is None


def test_last_seen_is_not_part_of_the_name_level(client):
    client.last_seen[1000018] = SEEN
    rows = client.as_user(LEADER_18).get("/participants/troopinfo/18?infolevel=name").json()
    assert all("last_seen" not in row for row in rows)


def test_last_seen_comes_with_the_individual_and_the_whole_contingent(client):
    client.last_seen[1000019] = SEEN
    one = client.as_user(CMT_PROGRAM).get("/participants/individual/1000019").json()
    assert datetime.fromisoformat(one["last_seen"]) == SEEN
    everyone = _by_name(client.as_user(CMT_PROGRAM).get("/participants/troopinfo"))
    assert datetime.fromisoformat(everyone["Bo Troop19"]["last_seen"]) == SEEN


def test_a_failing_database_leaves_last_seen_null_rather_than_failing_the_request(client, monkeypatch):
    from app import participants as participants_module

    async def _boom(member_nos):
        raise ConnectionError("Postgres is down")

    monkeypatch.setattr(participants_module, "db_list_last_seen", _boom)
    response = client.as_user(LEADER_18).get("/participants/troopinfo/18")
    assert response.status_code == 200
    assert all(row["last_seen"] is None for row in response.json())
