"""
/internal/people: who works in a unit, as other services (delivery) ask it when they give
someone work. One rule (services/unit_members.py) shared with the /users unit and team filters.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
import pytest_asyncio

from config import settings
from models.membership import UnitMembership
from models.org_unit import OrgUnit
from models.organization import Organization
from models.user import User
from services.unit_members import TEAM_MEMBER_ROLE
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID

API = "/api/identity/v1"
PEOPLE = f"{API}/internal/people"
UNIT_HEADS = f"{API}/internal/unit-heads"
BY_EMAIL = f"{PEOPLE}/by-email"


async def make_unit(client, code: str, unit_type: str, parent_id=None) -> str:
    body = {"code": code, "name": code, "unit_type": unit_type, **({"parent_id": parent_id} if parent_id else {})}
    res = await client.post(f"{API}/org-units", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def make_person(db_session, name: str, home_unit_id=None, status="active", org_id=TEST_ORG_ID) -> User:
    person = User(
        id=uuid.uuid4(), organization_id=org_id, name=name, email=f"{name.lower()}@example.com",
        user_type="employee", status=status, version=1, home_unit_id=uuid.UUID(home_unit_id) if home_unit_id else None,
    )
    db_session.add(person)
    await db_session.flush()
    return person


async def join_team(db_session, person: User, team_id: str, valid_to=None) -> None:
    db_session.add(UnitMembership(
        id=uuid.uuid4(), user_id=person.id, unit_id=uuid.UUID(team_id), member_role=TEAM_MEMBER_ROLE, valid_to=valid_to,
    ))
    await db_session.flush()


async def names(client, **params) -> list[str]:
    res = await client.get(PEOPLE, params={"organization_id": str(TEST_ORG_ID), **params})
    assert res.status_code == 200, res.text
    return [p["name"] for p in res.json()["data"]]


@pytest_asyncio.fixture
async def structure(async_client, db_session):
    """Branch -> Sales dept -> Inside team; Branch -> Ops dept. People placed around it."""
    branch = await make_unit(async_client, "BR", "branch")
    sales = await make_unit(async_client, "SALES", "department", branch)
    inside = await make_unit(async_client, "INSIDE", "team", sales)
    ops = await make_unit(async_client, "OPS", "department", branch)

    asha = await make_person(db_session, "Asha", home_unit_id=inside)  # works in the team
    await make_person(db_session, "Bina", home_unit_id=sales)  # works in the department itself
    chetan = await make_person(db_session, "Chetan", home_unit_id=ops)  # extra member of the team
    await join_team(db_session, chetan, inside)
    dev = await make_person(db_session, "Dev", home_unit_id=ops)  # was a member, until yesterday
    await join_team(db_session, dev, inside, valid_to=datetime.now(timezone.utc) - timedelta(days=1))
    await make_person(db_session, "Esha", home_unit_id=inside, status="deactivated")
    await make_person(db_session, "Farid")  # placed nowhere
    await db_session.commit()
    return {"branch": branch, "sales": sales, "inside": inside, "ops": ops, "asha": asha, "chetan": chetan}


@pytest.mark.asyncio
async def test_a_team_is_its_people_and_current_extra_members(async_client, structure):
    assert await names(async_client, unit_id=structure["inside"]) == ["Asha", "Chetan"]


@pytest.mark.asyncio
async def test_a_department_includes_the_teams_below_it(async_client, structure):
    assert await names(async_client, unit_id=structure["sales"]) == ["Asha", "Bina", "Chetan"]
    # Chetan's home is Ops; Dev's team membership has ended.
    assert await names(async_client, unit_id=structure["ops"]) == ["Chetan", "Dev"]


@pytest.mark.asyncio
async def test_without_a_unit_every_active_person_of_the_organization(async_client, structure):
    everyone = await names(async_client)
    assert {"Asha", "Bina", "Chetan", "Dev", "Farid"} <= set(everyone)
    assert "Esha" not in everyone


@pytest.mark.asyncio
async def test_one_person_is_checked_with_user_id(async_client, structure):
    assert await names(async_client, unit_id=structure["inside"], user_id=str(structure["chetan"].id)) == ["Chetan"]
    assert await names(async_client, unit_id=structure["ops"], user_id=str(structure["asha"].id)) == []


@pytest.mark.asyncio
async def test_a_unit_of_another_organization_is_not_found(async_client, db_session, structure):
    other = Organization(
        id=uuid.uuid4(), client_id=TEST_CLIENT_ID, name="Other", code="OTHER", email="o@o.example.com",
        base_currency="INR", fiscal_year_start="01-04", timezone="UTC", status="active",
    )
    db_session.add(other)
    await db_session.commit()
    res = await async_client.get(PEOPLE, params={"organization_id": str(other.id), "unit_id": structure["inside"]})
    assert res.status_code == 404
    # Nobody of this organization is anyone else's person.
    res = await async_client.get(PEOPLE, params={"organization_id": str(other.id)})
    assert res.json()["data"] == []


@pytest.mark.asyncio
async def test_the_users_team_filter_uses_the_same_rule(async_client, structure):
    res = await async_client.get(f"{API}/users", params={"team_id": structure["inside"], "status": "active"})
    assert sorted(u["name"] for u in res.json()["data"]) == ["Asha", "Chetan"]
    # `unit_id` stays where people work (their home unit): Chetan only joined the team.
    res = await async_client.get(f"{API}/users", params={"unit_id": structure["sales"], "status": "active"})
    assert sorted(u["name"] for u in res.json()["data"]) == ["Asha", "Bina"]


@pytest.mark.asyncio
async def test_the_internal_token_is_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID)}
    assert (await async_client.get(PEOPLE, params=params)).status_code == 403
    assert (await async_client.get(PEOPLE, params=params, headers={"X-FBOS-Internal-Token": "wrong"})).status_code == 403
    assert (await async_client.get(PEOPLE, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


@pytest.mark.asyncio
async def test_the_actor_names_unit_scopes_and_the_units_one_belongs_to(async_client, db_session, structure):
    from tests.test_user_access import act_as, make_user

    ops_team = await make_unit(async_client, "OPS-T", "team", structure["ops"])
    person = await make_user(db_session, "scoped@example.com", home_unit_id=uuid.UUID(structure["inside"]), grants=[
        ("delivery.task.read", uuid.UUID(structure["sales"]), False),  # within Sales only
        ("delivery.work_unit.read", None, False),  # company-wide
        ("delivery.time_entry.read", None, True),  # own records only
    ])
    await join_team(db_session, person, ops_team)
    await db_session.commit()
    act_as(person.id)

    plain = (await async_client.get(f"{API}/internal/authz/actor")).json()
    assert (plain["unit_scopes"], plain["member_unit_ids"]) == (None, None)

    actor = (await async_client.get(f"{API}/internal/authz/actor", params={"with_units": "true"})).json()
    # Sales and the team below it; codes held company-wide or only for one's own records aren't listed.
    assert actor["unit_scopes"] == {"delivery.task.read": sorted([structure["sales"], structure["inside"]])}
    # Home team Inside (with Sales and the branch above it), and the extra team in Ops (with Ops).
    assert actor["member_unit_ids"] == sorted([structure["branch"], structure["sales"], structure["inside"], structure["ops"], ops_team])


# --- /internal/unit-heads: whom to tell about a unit's work, and whom to escalate to ---------


@pytest.mark.asyncio
async def test_unit_heads_go_from_the_unit_up_with_active_heads_only(async_client, db_session, structure):
    gone = await make_person(db_session, "Gopal", home_unit_id=structure["branch"], status="deactivated")
    (await db_session.get(OrgUnit, uuid.UUID(structure["sales"]))).head_user_id = structure["asha"].id
    (await db_session.get(OrgUnit, uuid.UUID(structure["branch"]))).head_user_id = gone.id
    await db_session.commit()

    res = await async_client.get(UNIT_HEADS, params={"organization_id": str(TEST_ORG_ID), "unit_id": structure["inside"]})
    assert res.status_code == 200, res.text
    # The team has no head; the department's is Asha; the branch's has left, so it has none.
    assert [(u["name"], u["head_user_id"]) for u in res.json()["data"]] == [
        ("INSIDE", None), ("SALES", str(structure["asha"].id)), ("BR", None),
    ]


@pytest.mark.asyncio
async def test_unit_heads_of_a_unit_the_organization_lacks_are_not_found(async_client, structure):
    res = await async_client.get(UNIT_HEADS, params={"organization_id": str(TEST_ORG_ID), "unit_id": str(uuid.uuid4())})
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_unit_heads_need_the_internal_token_when_configured(async_client, monkeypatch, structure):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "unit_id": structure["inside"]}
    assert (await async_client.get(UNIT_HEADS, params=params)).status_code == 403
    assert (await async_client.get(UNIT_HEADS, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


EMPLOYEES = f"{API}/internal/people/employees"
# The test organization already holds "Test User"; narrowing by this domain leaves only the people a test adds.
ADDED = {"search": "@example.com", "limit": 100}


async def employees(client, **params) -> dict:
    res = await client.get(EMPLOYEES, params={"organization_id": str(TEST_ORG_ID), **ADDED, **params})
    assert res.status_code == 200, res.text
    return res.json()


def employee_names(body: dict) -> list[str]:
    return [e["name"] for e in body["data"] if e["email"] != "test@example.com"]


@pytest.mark.asyncio
async def test_employees_are_only_active_employee_users(async_client, db_session):
    await make_person(db_session, "Asha")
    await make_person(db_session, "Bina", status="deactivated")
    admin = await make_person(db_session, "Chetan")
    admin.user_type = "client_admin"
    await db_session.commit()

    body = await employees(async_client)
    assert employee_names(body) == ["Asha"]
    asha = next(e for e in body["data"] if e["name"] == "Asha")
    assert asha["email"] == "asha@example.com"
    assert body["has_more"] is False


@pytest.mark.asyncio
async def test_employees_can_be_searched_asked_for_by_id_and_paged(async_client, db_session):
    asha = await make_person(db_session, "Asha")
    await make_person(db_session, "Bina")
    await make_person(db_session, "Chetan")
    await db_session.commit()

    assert employee_names(await employees(async_client, search="bina")) == ["Bina"]
    assert employee_names(await employees(async_client, user_id=str(asha.id))) == ["Asha"]

    first = await employees(async_client, limit=2)
    assert [e["name"] for e in first["data"]] == ["Asha", "Bina"] and first["has_more"] is True
    # The fixture's own "Test User" sorts last.
    second = await employees(async_client, limit=2, offset=2)
    assert [e["name"] for e in second["data"]] == ["Chetan", "Test User"] and second["has_more"] is False


@pytest.mark.asyncio
async def test_employees_of_another_organization_are_not_answered(async_client, db_session):
    await make_person(db_session, "Asha")
    await db_session.commit()
    assert (await employees(async_client, organization_id=str(uuid.uuid4())))["data"] == []


@pytest.mark.asyncio
async def test_permission_narrows_to_people_who_hold_it(async_client, db_session, structure):
    from models.user_permission import UserPermission

    # Asha holds it company-wide, Chetan only for his own records; Gita's grant has ended.
    gita = await make_person(db_session, "Gita")
    for person, self_only, valid_to in (
        (structure["asha"], False, None),
        (structure["chetan"], True, None),
        (gita, False, datetime.now(timezone.utc) - timedelta(days=1)),
    ):
        db_session.add(UserPermission(
            organization_id=TEST_ORG_ID, user_id=person.id, permission_code="revenue.lead.write",
            self_only=self_only, valid_to=valid_to,
        ))
    await db_session.commit()

    holders = await names(async_client, permission="revenue.lead.write")
    assert {"Asha", "Chetan"} <= set(holders)
    assert not {"Bina", "Farid", "Gita", "Esha"} & set(holders)
    # With a unit too: only holders who work there.
    assert await names(async_client, unit_id=structure["ops"], permission="revenue.lead.write") == ["Chetan"]


@pytest.mark.asyncio
async def test_people_by_email_are_active_people_of_the_organization_in_any_case(async_client, db_session, structure):
    """Revenue's lead import names owners by email: only active people of the organization, any case."""
    from models.user_permission import UserPermission

    db_session.add(UserPermission(organization_id=TEST_ORG_ID, user_id=structure["asha"].id, permission_code="revenue.lead.write"))
    await make_person(db_session, "Left", status="inactive")
    await db_session.commit()

    params = {"organization_id": str(TEST_ORG_ID), "email": ["ASHA@example.com", " bina@example.com ", "left@example.com", "nobody@x.in"]}
    res = await async_client.get(BY_EMAIL, params=params)
    assert res.status_code == 200, res.text
    assert {(p["name"], p["email"]) for p in res.json()["data"]} == {("Asha", "asha@example.com"), ("Bina", "bina@example.com")}

    # With a permission too: only those who hold it.
    res = await async_client.get(BY_EMAIL, params={**params, "permission": "revenue.lead.write"})
    assert [p["name"] for p in res.json()["data"]] == ["Asha"]


@pytest.mark.asyncio
async def test_people_by_email_need_the_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "email": ["a@b.in"]}
    assert (await async_client.get(BY_EMAIL, params=params)).status_code == 403
    assert (await async_client.get(BY_EMAIL, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


# --- /internal/people/names: the names other services show on their records ---------------

NAMES = f"{PEOPLE}/names"


@pytest.mark.asyncio
async def test_names_are_given_for_the_ids_asked_including_people_who_left(async_client, db_session):
    asha = await make_person(db_session, "Asha")
    gone = await make_person(db_session, "Esha", status="deactivated")
    await make_person(db_session, "Farid")  # not asked for
    await db_session.commit()
    res = await async_client.get(
        NAMES, params={"organization_id": str(TEST_ORG_ID), "user_id": [str(asha.id), str(gone.id), str(uuid.uuid4())]}
    )
    assert res.status_code == 200, res.text
    assert {p["name"] for p in res.json()["data"]} == {"Asha", "Esha"}
    assert set(res.json()["data"][0]) == {"id", "name"}


@pytest.mark.asyncio
async def test_names_never_cross_organizations(async_client, db_session):
    other = Organization(
        id=uuid.uuid4(), client_id=TEST_CLIENT_ID, name="Other", code="OTHER", email="o@o.example.com",
        base_currency="INR", fiscal_year_start="01-04", timezone="UTC", status="active",
    )
    db_session.add(other)
    await db_session.flush()
    outsider = await make_person(db_session, "Ravi", org_id=other.id)
    await db_session.commit()
    res = await async_client.get(NAMES, params={"organization_id": str(TEST_ORG_ID), "user_id": [str(outsider.id)]})
    assert res.status_code == 200
    assert res.json()["data"] == []


@pytest.mark.asyncio
async def test_names_need_at_least_one_id_and_the_internal_token(async_client, monkeypatch):
    assert (await async_client.get(NAMES, params={"organization_id": str(TEST_ORG_ID)})).status_code == 422
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "user_id": [str(uuid.uuid4())]}
    assert (await async_client.get(NAMES, params=params)).status_code == 403
    assert (await async_client.get(NAMES, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


# --- /internal/org-units: other services check units they are told to use -----------------

UNITS = f"{API}/internal/org-units"


@pytest.mark.asyncio
async def test_units_are_given_with_their_status_and_never_across_organizations(async_client, db_session):
    branch = await make_unit(async_client, "HQ", "branch")
    department = await make_unit(async_client, "MKT", "department", branch)
    team = await make_unit(async_client, "SEO", "team", department)
    other = Organization(
        id=uuid.uuid4(), client_id=TEST_CLIENT_ID, name="Other", code="OTHER2", email="o2@o.example.com",
        base_currency="INR", fiscal_year_start="01-04", timezone="UTC", status="active",
    )
    db_session.add(other)
    await db_session.commit()
    res = await async_client.get(UNITS, params={"organization_id": str(other.id), "unit_id": [team]})
    assert res.status_code == 200 and res.json()["data"] == []

    res = await async_client.get(UNITS, params={"organization_id": str(TEST_ORG_ID), "unit_id": [team, str(uuid.uuid4())]})
    assert res.status_code == 200, res.text
    [found] = res.json()["data"]
    assert (found["id"], found["code"], found["unit_type"], found["status"], found["path"]) == (
        team,
        "SEO",
        "team",
        "active",
        f"/{branch}/{department}/{team}/",
    )


@pytest.mark.asyncio
async def test_units_need_the_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "unit_id": [str(uuid.uuid4())]}
    assert (await async_client.get(UNITS, params=params)).status_code == 403
    assert (await async_client.get(UNITS, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


@pytest.mark.asyncio
async def test_one_person_comes_with_their_home_unit(async_client, db_session):
    """Revenue asks for the opportunity owner's unit, and delivery asks for manager_user_id."""
    unit = await make_unit(async_client, "BR-HU", "branch")
    boss = await make_person(db_session, "Boss", home_unit_id=unit)
    owner = await make_person(db_session, "Owner", home_unit_id=unit)
    owner.manager_user_id = boss.id
    await db_session.commit()
    res = await async_client.get(PEOPLE, params={"organization_id": str(TEST_ORG_ID), "user_id": str(owner.id)})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == [
        {"id": str(owner.id), "name": "Owner", "home_unit_id": unit, "manager_user_id": str(boss.id)}
    ]


@pytest.mark.asyncio
async def test_units_can_be_looked_up_by_code_case_insensitively(async_client):
    branch = await make_unit(async_client, "BR-LOOK", "branch")
    dept = await make_unit(async_client, "DEL-WEB", "department", branch)
    res = await async_client.get(
        f"{UNITS}/by-code",
        params={"organization_id": str(TEST_ORG_ID), "code": ["del-web", "MISSING"]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == [
        {
            "id": dept,
            "code": "DEL-WEB",
            "name": "DEL-WEB",
            "unit_type": "department",
            "status": "active",
            "path": f"/{branch}/{dept}/",
        }
    ]
