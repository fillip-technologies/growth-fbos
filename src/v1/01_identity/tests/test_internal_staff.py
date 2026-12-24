"""/internal/people/staff: paged active staff users (including client_admin) for announcements."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from config import settings
from models.membership import UnitMembership
from models.organization import Organization
from models.user import User
from services.permission_catalog import PERMISSION_CATALOG, member_permission_codes
from services.unit_members import TEAM_MEMBER_ROLE
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID

API = "/api/identity/v1"
STAFF = f"{API}/internal/people/staff"


async def _make_unit(client, code: str, unit_type: str, parent_id=None) -> str:
    body = {"code": code, "name": code, "unit_type": unit_type, **({"parent_id": parent_id} if parent_id else {})}
    res = await client.post(f"{API}/org-units", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def _make_user(
    db_session,
    name: str,
    *,
    user_type: str = "employee",
    status: str = "active",
    home_unit_id=None,
    org_id=TEST_ORG_ID,
) -> User:
    user = User(
        id=uuid.uuid4(),
        organization_id=org_id,
        name=name,
        email=f"{name.lower().replace(' ', '.')}.{uuid.uuid4().hex[:6]}@example.com",
        user_type=user_type,
        status=status,
        version=1,
        home_unit_id=uuid.UUID(home_unit_id) if home_unit_id else None,
    )
    db_session.add(user)
    await db_session.flush()
    return user


@pytest.mark.asyncio
async def test_announcement_codes_are_admin_only():
    codes = {"communication.announcement.post", "communication.announcement.manage"}
    all_codes = {code for code, _, _ in PERMISSION_CATALOG}
    assert codes <= all_codes
    member_codes = set(member_permission_codes(list(all_codes)))
    assert not (codes & member_codes)


@pytest.mark.asyncio
async def test_staff_includes_client_admin_and_excludes_non_staff_and_inactive(async_client, db_session):
    emp = await _make_user(db_session, "Asha", user_type="employee")
    contractor = await _make_user(db_session, "Bina", user_type="contractor")
    admin = await _make_user(db_session, "Chitra", user_type="client_admin")
    await _make_user(db_session, "Cust", user_type="client_user")
    await _make_user(db_session, "Plat", user_type="platform_admin")
    await _make_user(db_session, "Left", user_type="employee", status="deactivated")
    other_org = Organization(
        id=uuid.uuid4(), client_id=TEST_CLIENT_ID, name="Other", code=f"O{uuid.uuid4().hex[:6]}",
        email=f"{uuid.uuid4().hex[:6]}@example.com", base_currency="INR", fiscal_year_start="01-04",
        timezone="UTC", status="active",
    )
    db_session.add(other_org)
    await db_session.flush()
    await _make_user(db_session, "Outsider", user_type="employee", org_id=other_org.id)
    await db_session.commit()

    res = await async_client.get(STAFF, params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 200, res.text
    body = res.json()
    ids = {row["id"] for row in body["data"]}
    assert {str(emp.id), str(contractor.id), str(admin.id)} <= ids
    names = {row["name"] for row in body["data"]}
    assert "Cust" not in names
    assert "Plat" not in names
    assert "Left" not in names
    assert "Outsider" not in names
    assert body["expanded_unit_ids"] == []
    assert body["has_more"] is False


@pytest.mark.asyncio
async def test_staff_filters_units_descendants_and_extra_teams_and_returns_expanded_ids(async_client, db_session):
    branch = await _make_unit(async_client, "HQ", "branch")
    dept_eng = await _make_unit(async_client, "ENG", "department", branch)
    team_be = await _make_unit(async_client, "BE", "team", dept_eng)
    dept_sales = await _make_unit(async_client, "SALES", "department", branch)

    in_dept = await _make_user(db_session, "InDept", home_unit_id=dept_eng)
    in_child = await _make_user(db_session, "InChild", home_unit_id=team_be)
    extra = await _make_user(db_session, "ExtraMember", home_unit_id=dept_sales)
    expired = await _make_user(db_session, "ExpiredMember", home_unit_id=dept_sales)
    other = await _make_user(db_session, "OnlySales", home_unit_id=dept_sales)
    db_session.add(UnitMembership(id=uuid.uuid4(), user_id=extra.id, unit_id=uuid.UUID(team_be), member_role=TEAM_MEMBER_ROLE))
    db_session.add(
        UnitMembership(
            id=uuid.uuid4(),
            user_id=expired.id,
            unit_id=uuid.UUID(team_be),
            member_role=TEAM_MEMBER_ROLE,
            valid_to=datetime.now(timezone.utc) - timedelta(days=1),
        )
    )
    await db_session.commit()

    res = await async_client.get(STAFF, params={"organization_id": str(TEST_ORG_ID), "unit_id": [dept_eng]})
    assert res.status_code == 200, res.text
    body = res.json()
    ids = {row["id"] for row in body["data"]}
    assert ids == {str(in_dept.id), str(in_child.id), str(extra.id)}
    assert str(expired.id) not in ids
    assert str(other.id) not in ids
    assert set(body["expanded_unit_ids"]) == {dept_eng, team_be}


@pytest.mark.asyncio
async def test_staff_pages_cleanly_and_needs_internal_token(async_client, db_session, monkeypatch):
    for i in range(5):
        await _make_user(db_session, f"Staff {i}")
    await db_session.commit()

    p1 = await async_client.get(STAFF, params={"organization_id": str(TEST_ORG_ID), "limit": 2, "offset": 0})
    assert p1.status_code == 200
    assert len(p1.json()["data"]) == 2
    assert p1.json()["has_more"] is True

    all_ids = [r["id"] for r in p1.json()["data"]]
    offset = 2
    while True:
        pn = await async_client.get(STAFF, params={"organization_id": str(TEST_ORG_ID), "limit": 2, "offset": offset})
        assert pn.status_code == 200
        all_ids.extend(r["id"] for r in pn.json()["data"])
        if not pn.json()["has_more"]:
            break
        offset += 2
    assert len(all_ids) == len(set(all_ids)) >= 5

    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID)}
    assert (await async_client.get(STAFF, params=params)).status_code == 403
    assert (await async_client.get(STAFF, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200
    # Unknown unit id is 404
    assert (
        await async_client.get(
            STAFF,
            params={"organization_id": str(TEST_ORG_ID), "unit_id": [str(uuid.uuid4())]},
            headers={"X-FBOS-Internal-Token": "s3cret"},
        )
    ).status_code == 404
