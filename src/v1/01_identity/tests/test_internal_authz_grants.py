"""/internal/authz/grants with optional organization_id & with_units for service report workers (RB-4)."""
import uuid

import pytest

from models.client import Client
from models.membership import UnitMembership
from models.organization import Organization
from models.user import User
from models.user_permission import UserPermission
from services.unit_members import TEAM_MEMBER_ROLE
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID
from tests.test_internal_people import API, make_person, make_unit

pytestmark = pytest.mark.asyncio
GRANTS = f"{API}/internal/authz/grants"


async def test_grants_with_units_includes_sub_units_and_member_teams(async_client, db_session):
    branch = await make_unit(async_client, "BLR", "branch")
    dept = await make_unit(async_client, "ENG", "department", parent_id=branch)
    team = await make_unit(async_client, "CORE", "team", parent_id=dept)
    other_team = await make_unit(async_client, "QA", "team", parent_id=dept)

    person = await make_person(db_session, "Lead User", home_unit_id=team)
    db_session.add(
        UnitMembership(id=uuid.uuid4(), user_id=person.id, unit_id=uuid.UUID(other_team), member_role=TEAM_MEMBER_ROLE)
    )
    db_session.add_all(
        [
            UserPermission(
                id=uuid.uuid4(),
                organization_id=TEST_ORG_ID,
                user_id=person.id,
                permission_code="delivery.task.read",
                scope_unit_id=uuid.UUID(dept),
                self_only=False,
            ),
            UserPermission(
                id=uuid.uuid4(),
                organization_id=TEST_ORG_ID,
                user_id=person.id,
                permission_code="people.leave.approve",
                scope_unit_id=None,
                self_only=True,
            ),
        ]
    )
    await db_session.commit()

    # Plain legacy call (user_id only) keeps working identically
    basic = await async_client.get(GRANTS, params={"user_id": str(person.id)})
    assert basic.status_code == 200, basic.text
    assert basic.json()["unit_scopes"] is None

    # Enriched call for RB-4 report rows
    res = await async_client.get(
        GRANTS,
        params={"user_id": str(person.id), "organization_id": str(TEST_ORG_ID), "with_units": "true"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["is_superuser"] is False
    # people.appraisal.read, people.training.read and people.leave.apply: everyone holds their own (EVERYONE_HOLDS).
    assert set(body["own_records_only"]) == {
        "people.leave.approve",
        "people.appraisal.read",
        "people.training.read",
        "people.leave.apply",
    }
    # Department grant covers ENG and both child teams CORE and QA
    assert set(body["unit_scopes"]["delivery.task.read"]) == {dept, team, other_team}
    # Membership includes BLR (root), ENG (ancestor of CORE), CORE (home), and QA (extra team)
    assert set(body["member_unit_ids"]) == {branch, dept, team, other_team}


async def test_grants_fail_closed_across_organizations_for_non_client_admin(async_client, db_session):
    other_org = Organization(
        id=uuid.uuid4(),
        client_id=TEST_CLIENT_ID,
        name="Sister Org",
        code="SIS",
        email="sis@example.com",
        base_currency="INR",
        fiscal_year_start="01-04",
        timezone="Asia/Kolkata",
        status="active",
        relationship="own",
    )
    other_client = Client(id=uuid.uuid4(), name="Rival", code="RIV", contact_email="r@example.com", status="active")
    rival_org = Organization(
        id=uuid.uuid4(),
        client_id=other_client.id,
        name="Rival Org",
        code="RIVO",
        email="ro@example.com",
        base_currency="INR",
        fiscal_year_start="01-04",
        timezone="Asia/Kolkata",
        status="active",
        relationship="own",
    )
    db_session.add_all([other_org, other_client, rival_org])

    person = await make_person(db_session, "Regular")
    db_session.add(
        UserPermission(
            id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_id=person.id,
            permission_code="revenue.invoice.read",
            self_only=False,
        )
    )
    admin = User(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Client Admin",
        email="ca@example.com",
        user_type="client_admin",
        status="active",
        version=1,
    )
    db_session.add(admin)
    await db_session.commit()

    # Regular user asking for sister org gets no grants (and no EVERYONE_HOLDS)
    denied = await async_client.get(
        GRANTS, params={"user_id": str(person.id), "organization_id": str(other_org.id), "with_units": "true"}
    )
    assert denied.status_code == 200
    assert denied.json()["grants"] == []
    assert denied.json()["is_superuser"] is False

    # client_admin asking for sister org under same client succeeds as superuser
    allowed_admin = await async_client.get(
        GRANTS, params={"user_id": str(admin.id), "organization_id": str(other_org.id), "with_units": "true"}
    )
    assert allowed_admin.status_code == 200
    assert allowed_admin.json()["is_superuser"] is True

    # client_admin asking for another client's org fails closed
    denied_rival = await async_client.get(
        GRANTS, params={"user_id": str(admin.id), "organization_id": str(rival_org.id), "with_units": "true"}
    )
    assert denied_rival.status_code == 200
    assert denied_rival.json()["grants"] == []
    assert denied_rival.json()["is_superuser"] is False
