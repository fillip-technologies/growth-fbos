"""
Tests for ES-1 / ES-2 login-employee sync behavior in 01_identity:
- Invite stores optional `date_of_joining` and exposes it via `/users` and `/internal/people/employees`
- `/internal/people/employees` returns `date_of_joining`, `invitation_accepted_at`, `created_at`
- Linked employees (`user_type == "employee"` and `people_managed_at` set) reject direct profile edits
  on `PATCH /users/{id}` with 409 `USER_MANAGED_BY_PEOPLE` (no service names in user-visible text)
- `PUT /internal/people/users/{id}/employment` still updates managed employees
- Unlinked employees, `client_admin`, `contractor`, `client_user`, and second-company isolation keep working
"""
from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select

from config import settings
from main import app
from models.organization import Organization
from models.user import User
from services.user_service import PERM_READ, PERM_UPDATE
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID, TEST_USER_ID
from tests.test_user_access import API, act_as, invitation_token, make_units, make_user

pytestmark = pytest.mark.asyncio


def _internal_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    return {"X-FBOS-Internal-Token": "s3cret"}


async def _invite_and_accept(async_client, db_session, payload: dict) -> dict:
    res = await async_client.post(f"{API}/users", json=payload)
    assert res.status_code == 201, res.text
    user_id = res.json()["id"]
    token = await invitation_token(db_session, user_id)
    accepted = await async_client.post(
        f"{API}/auth/invitations/accept",
        json={"token": token, "password": "CorrectHorse123!"},
    )
    assert accepted.status_code == 204, accepted.text
    detail = await async_client.get(f"{API}/users/{user_id}")
    assert detail.status_code == 200, detail.text
    return detail.json()


async def test_invite_date_of_joining_and_internal_employees_dates(async_client, db_session, monkeypatch):
    headers = _internal_headers(monkeypatch)

    with_date = await _invite_and_accept(
        async_client,
        db_session,
        {
            "name": "Asha Rao",
            "email": "asha.es1@example.com",
            "employee_code": "EMP-10",
            "user_type": "employee",
            "date_of_joining": "2026-03-15",
        },
    )
    without_date = await _invite_and_accept(
        async_client,
        db_session,
        {
            "name": "Bala Nair",
            "email": "bala.es1@example.com",
            "user_type": "employee",
        },
    )
    invited_only = await async_client.post(
        f"{API}/users",
        json={
            "name": "Invited Still",
            "email": "invited.still@example.com",
            "user_type": "employee",
            "date_of_joining": "2026-04-01",
        },
    )
    assert invited_only.status_code == 201, invited_only.text

    assert with_date["date_of_joining"] == "2026-03-15"
    assert without_date["date_of_joining"] is None
    assert invited_only.json()["date_of_joining"] == "2026-04-01"

    res = await async_client.get(
        f"{API}/internal/people/employees",
        params={"organization_id": str(TEST_ORG_ID)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    rows = {row["id"]: row for row in res.json()["data"]}

    assert invited_only.json()["id"] not in rows
    asha = rows[with_date["id"]]
    bala = rows[without_date["id"]]
    assert asha["date_of_joining"] == "2026-03-15"
    assert asha["invitation_accepted_at"] is not None
    assert asha["created_at"] is not None
    assert bala["date_of_joining"] is None
    assert bala["invitation_accepted_at"] is not None
    assert bala["created_at"] is not None


async def test_managed_employee_blocks_direct_profile_edits_but_allows_internal_sync(
    async_client, db_session, monkeypatch
):
    headers = _internal_headers(monkeypatch)
    units = await make_units(async_client)
    boss_id = str((await make_user(db_session, "boss.es2@example.com", user_type="employee")).id)
    emp = await _invite_and_accept(
        async_client,
        db_session,
        {
            "name": "Priya Sen",
            "email": "priya.es2@example.com",
            "user_type": "employee",
            "date_of_joining": "2026-01-10",
        },
    )

    declare = await async_client.put(
        f"{API}/internal/people/users/{emp['id']}/employment",
        params={"organization_id": str(TEST_ORG_ID)},
        headers=headers,
        json={"name": "Priya Sen", "employee_code": "PR-1", "home_unit_id": units["DEPT-A"]},
    )
    assert declare.status_code == 200, declare.text

    current = (await async_client.get(f"{API}/users/{emp['id']}")).json()
    assert current["managed_by_people"] is True
    etag = f'"{current["version"]}"'

    for body in (
        {"name": "Renamed In Identity"},
        {"phone": "+91 98350 11111"},
        {"employee_code": "PR-999"},
        {"home_unit_id": units["DEPT-B"]},
        {"manager_user_id": boss_id},
    ):
        blocked = await async_client.patch(
            f"{API}/users/{emp['id']}",
            json=body,
            headers={"If-Match": etag},
        )
        assert blocked.status_code == 409, f"Expected 409 for {body}: {blocked.status_code} {blocked.text}"
        err = blocked.json()
        assert err["code"] == "USER_MANAGED_BY_PEOPLE"
        msg = (err.get("detail") or err.get("message") or "").lower()
        assert msg and "people" not in msg and "identity" not in msg

    noop = await async_client.patch(
        f"{API}/users/{emp['id']}",
        json={},
        headers={"If-Match": etag},
    )
    assert noop.status_code == 200, noop.text

    internal_update = await async_client.put(
        f"{API}/internal/people/users/{emp['id']}/employment",
        params={"organization_id": str(TEST_ORG_ID)},
        headers=headers,
        json={
            "name": "Priya Verma",
            "phone": "+91 98350 22222",
            "employee_code": "PR-2",
            "home_unit_id": units["DEPT-B"],
            "manager_user_id": boss_id,
        },
    )
    assert internal_update.status_code == 200, internal_update.text
    after = (await async_client.get(f"{API}/users/{emp['id']}")).json()
    assert after["name"] == "Priya Verma"
    assert after["phone"] == "+91 98350 22222"
    assert after["employee_code"] == "PR-2"
    assert after["home_unit"]["id"] == units["DEPT-B"]
    assert after["manager"]["id"] == boss_id


async def test_unlinked_employee_non_employees_and_second_org_code_editing(async_client, db_session):
    unlinked_id = (await make_user(db_session, "unlinked.es2@example.com", user_type="employee")).id
    other = await make_user(db_session, "other.es2@example.com", user_type="employee")
    other.employee_code = "TAKEN-01"
    ca_actor = await make_user(db_session, "ca.actor.es2@example.com", user_type="client_admin")
    ca_actor_id = ca_actor.id
    await db_session.commit()

    # Duplicate code rejected (case-insensitive)
    dup = await async_client.patch(
        f"{API}/users/{unlinked_id}",
        json={"employee_code": "taken-01"},
        headers={"If-Match": '"1"'},
    )
    assert dup.status_code == 409, dup.text
    assert dup.json()["code"] == "DUPLICATE_CODE"

    # Unlinked employee can update name, phone, and unique employee_code
    updated = await async_client.patch(
        f"{API}/users/{unlinked_id}",
        json={"name": "Unlinked Updated", "phone": "+91 98350 33333", "employee_code": "free-01"},
        headers={"If-Match": '"1"'},
    )
    assert updated.status_code == 200, updated.text
    u_body = updated.json()
    assert u_body["employee_code"] == "free-01"

    # Changing only casing on the same user does not conflict with itself
    recase = await async_client.patch(
        f"{API}/users/{unlinked_id}",
        json={"employee_code": "FREE-01"},
        headers={"If-Match": f'"{u_body["version"]}"'},
    )
    assert recase.status_code == 200, recase.text
    assert recase.json()["employee_code"] == "FREE-01"

    # Clearing employee_code with empty string resets it to null
    cleared = await async_client.patch(
        f"{API}/users/{unlinked_id}",
        json={"employee_code": ""},
        headers={"If-Match": f'"{recase.json()["version"]}"'},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["employee_code"] is None

    # Non-employee user types remain editable even if people_managed_at is populated
    try:
        for utype in ("contractor", "client_user", "client_admin"):
            if utype == "client_admin":
                act_as(ca_actor_id, org_id=TEST_ORG_ID, user_type="client_admin")
            u_id = (await make_user(db_session, f"{utype}.es2@example.com", user_type=utype)).id
            db_row = await db_session.scalar(select(User).where(User.id == u_id))
            db_row.people_managed_at = datetime.now(timezone.utc)
            await db_session.commit()

            res = await async_client.patch(
                f"{API}/users/{u_id}",
                json={"name": f"{utype} edited", "employee_code": f"C-{utype.upper()}"},
                headers={"If-Match": '"1"'},
            )
            assert res.status_code == 200, f"Expected 200 for {utype}: {res.text}"
    finally:
        act_as(TEST_USER_ID, org_id=TEST_ORG_ID, user_type="employee")

    # Second organization isolation: another org can reuse TAKEN-01 without conflict
    org_b = Organization(
        id=uuid.uuid4(),
        client_id=TEST_CLIENT_ID,
        code="ORGB",
        name="Org B",
        email="orgb@example.com",
        base_currency="INR",
        fiscal_year_start="04-01",
        timezone="Asia/Kolkata",
        status="active",
    )
    db_session.add(org_b)
    await db_session.flush()
    admin_b_id = (
        await make_user(
            db_session,
            "admin.orgb@example.com",
            org_id=org_b.id,
            user_type="client_admin",
            grants=[(PERM_READ, None, False), (PERM_UPDATE, None, False)],
        )
    ).id
    emp_b_id = (await make_user(db_session, "emp.orgb@example.com", org_id=org_b.id, user_type="employee")).id

    act_as(admin_b_id, org_id=org_b.id, user_type="client_admin")
    try:
        res_b = await async_client.patch(
            f"{API}/users/{emp_b_id}",
            json={"employee_code": "TAKEN-01"},
            headers={"If-Match": '"1"'},
        )
        assert res_b.status_code == 200, res_b.text
        assert res_b.json()["employee_code"] == "TAKEN-01"
    finally:
        act_as(TEST_USER_ID, org_id=TEST_ORG_ID, user_type="employee")
