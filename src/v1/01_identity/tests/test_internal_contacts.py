"""/internal/people/contacts: how communication reaches the people it notifies."""
import uuid

import pytest

from config import settings
from models.organization import Organization
from models.user import User
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID

API = "/api/identity/v1"
CONTACTS = f"{API}/internal/people/contacts"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b9999")


async def person(db, name, *, user_type="employee", status="active", phone=None, org_id=TEST_ORG_ID) -> User:
    user = User(
        id=uuid.uuid4(), organization_id=org_id, name=name, email=f"{name.lower()}@example.com", phone=phone,
        user_type=user_type, status=status, version=1,
    )
    db.add(user)
    await db.flush()
    return user


def ask(client, ids, org=TEST_ORG_ID, **kw):
    params = [("organization_id", str(org)), *(("user_id", str(i)) for i in ids)]
    return client.get(CONTACTS, params=params, **kw)


@pytest.mark.asyncio
async def test_every_active_user_type_is_answered_with_email_and_phone(async_client, db_session):
    employee = await person(db_session, "Asha", phone="+919800000001")
    admin = await person(db_session, "Boss", user_type="client_admin")
    await db_session.commit()

    res = await ask(async_client, [employee.id, admin.id])

    assert res.status_code == 200, res.text
    by_name = {p["name"]: p for p in res.json()["data"]}
    assert by_name["Asha"] == {
        "id": str(employee.id), "name": "Asha", "email": "asha@example.com", "phone": "+919800000001", "user_type": "employee",
    }
    assert by_name["Boss"]["email"] == "boss@example.com" and by_name["Boss"]["phone"] is None
    assert by_name["Boss"]["user_type"] == "client_admin"


@pytest.mark.asyncio
async def test_people_who_are_not_active_are_left_out(async_client, db_session):
    gone = await person(db_session, "Gone", status="deactivated")
    invited = await person(db_session, "Invited", status="invited")
    here = await person(db_session, "Here")
    await db_session.commit()
    res = await ask(async_client, [gone.id, invited.id, here.id])
    assert [p["name"] for p in res.json()["data"]] == ["Here"]


@pytest.mark.asyncio
async def test_a_user_of_another_organization_gets_nothing_back(async_client, db_session):
    db_session.add(Organization(
        id=OTHER_ORG_ID, client_id=TEST_CLIENT_ID, name="Other", email="other@example.com", base_currency="INR",
        fiscal_year_start="01-04", timezone="Asia/Kolkata", status="active", relationship="own",
    ))
    await db_session.flush()
    outsider = await person(db_session, "Outsider", org_id=OTHER_ORG_ID)
    insider = await person(db_session, "Insider")
    await db_session.commit()

    res = await ask(async_client, [outsider.id, insider.id])
    assert [p["name"] for p in res.json()["data"]] == ["Insider"]
    # The other organization's own question still works for its own users.
    assert [p["name"] for p in (await ask(async_client, [outsider.id], org=OTHER_ORG_ID)).json()["data"]] == ["Outsider"]
    assert (await ask(async_client, [uuid.uuid4()])).json()["data"] == []


@pytest.mark.asyncio
async def test_the_internal_token_is_required_when_configured(async_client, db_session, monkeypatch):
    user = await person(db_session, "Asha")
    await db_session.commit()
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    assert (await ask(async_client, [user.id])).status_code == 403
    assert (await ask(async_client, [user.id], headers={"X-FBOS-Internal-Token": "wrong"})).status_code == 403
    assert (await ask(async_client, [user.id], headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


@pytest.mark.asyncio
async def test_at_least_one_user_id_is_needed_and_no_more_than_the_limit_is_read(async_client, db_session):
    assert (await async_client.get(CONTACTS, params={"organization_id": str(TEST_ORG_ID)})).status_code == 422
    ids = [uuid.uuid4() for _ in range(250)]
    first = await person(db_session, "Asha")
    await db_session.commit()
    res = await ask(async_client, [*ids, first.id])  # the 251st id is past the limit and is ignored
    assert res.status_code == 200 and res.json()["data"] == []


@pytest.mark.asyncio
async def test_admins_are_client_admins_and_holders_of_the_admin_role_and_nobody_else(async_client, db_session):
    from models.rbac import Role, RoleAssignment

    boss = await person(db_session, "Boss", user_type="client_admin")
    holder = await person(db_session, "Holder")
    other_role = await person(db_session, "Viewer")
    plain = await person(db_session, "Plain")
    gone = await person(db_session, "Gone", user_type="client_admin", status="deactivated")
    admin_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="admin", name="Admin", is_system=True, version=1)
    viewer_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="viewer", name="Viewer", version=1)
    db_session.add_all([admin_role, viewer_role])
    await db_session.flush()
    db_session.add_all([
        RoleAssignment(organization_id=TEST_ORG_ID, user_id=holder.id, role_id=admin_role.id),
        RoleAssignment(organization_id=TEST_ORG_ID, user_id=other_role.id, role_id=viewer_role.id),
    ])
    await db_session.commit()

    res = await async_client.get(CONTACTS, params={"organization_id": str(TEST_ORG_ID), "admins": "true"})
    assert res.status_code == 200, res.text
    assert sorted(p["name"] for p in res.json()["data"]) == ["Boss", "Holder"]
    # Together with named users: both, once each.
    both = await async_client.get(
        CONTACTS, params=[("organization_id", str(TEST_ORG_ID)), ("admins", "true"), ("user_id", str(plain.id)), ("user_id", str(boss.id))]
    )
    assert sorted(p["name"] for p in both.json()["data"]) == ["Boss", "Holder", "Plain"]
    assert gone.id not in {uuid.UUID(p["id"]) for p in both.json()["data"]}


@pytest.mark.asyncio
async def test_a_client_admin_of_a_sister_company_is_an_admin_here_and_one_of_another_client_is_not(async_client, db_session):
    from datetime import date, timedelta

    from models.client import Client

    other_client = Client(
        id=uuid.uuid4(), name="Other Group", code="OTHER-GROUP", contact_email="ops@other.example.com",
        subscription_start=date.today() - timedelta(days=1), subscription_end=date.today() + timedelta(days=365),
    )
    db_session.add(other_client)
    await db_session.flush()
    sister_org, stranger_org = uuid.uuid4(), uuid.uuid4()
    for org_id, client_id, name in ((sister_org, TEST_CLIENT_ID, "Sister"), (stranger_org, other_client.id, "Stranger")):
        db_session.add(Organization(
            id=org_id, client_id=client_id, name=name, email=f"{name.lower()}@example.com", base_currency="INR",
            fiscal_year_start="01-04", timezone="Asia/Kolkata", status="active", relationship="own",
        ))
    await db_session.flush()
    await person(db_session, "SisterAdmin", user_type="client_admin", org_id=sister_org)
    await person(db_session, "SisterStaff", org_id=sister_org)
    await person(db_session, "StrangerAdmin", user_type="client_admin", org_id=stranger_org)
    await person(db_session, "HomeAdmin", user_type="client_admin")
    await db_session.commit()

    res = await async_client.get(CONTACTS, params={"organization_id": str(TEST_ORG_ID), "admins": "true"})
    assert sorted(p["name"] for p in res.json()["data"]) == ["HomeAdmin", "SisterAdmin"]  # not the sister's staff, not another client's admin
    # A suspended organization has no admins to ask for.
    from sqlalchemy import update

    await db_session.execute(update(Organization).where(Organization.id == TEST_ORG_ID).values(status="suspended"))
    await db_session.commit()
    again = await async_client.get(CONTACTS, params={"organization_id": str(TEST_ORG_ID), "admins": "true"})
    assert [p["name"] for p in again.json()["data"]] == ["HomeAdmin"]  # the home organization's own admins only
