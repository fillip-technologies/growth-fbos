"""
Whoever manages people's access (HR) may hand out any role People can assign, even where the
role holds more than they do; System Administrator and one-off permissions still follow the
no-escalation rule, and roles only gain permissions from someone who holds them company-wide.
"""
import uuid

import pytest
from models.rbac import Role, RolePermission
from tests.conftest import TEST_ORG_ID
from tests.test_user_access import API, act_as, make_units, make_user

HR_GRANTS = [
    ("identity.user.read", None, False),
    ("identity.user.create", None, False),
    ("identity.user_permission.read", None, False),
    ("identity.user_permission.manage", None, False),
    ("identity.role.read", None, False),
    ("identity.role.create", None, False),
    ("identity.role.update", None, False),
    ("identity.role_assignment.create", None, False),
    ("identity.role_assignment.delete", None, False),
]
BEYOND_HR = "identity.user.deactivate"  # in the role, not held by HR


async def make_role(db_session, code: str, permissions: list[str], assignable_by_people: bool = True) -> Role:
    role = Role(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code=code, name=code,
        is_system=not assignable_by_people, assignable_by_people=assignable_by_people, version=1,
    )
    db_session.add(role)
    await db_session.flush()
    for permission in permissions:
        db_session.add(RolePermission(role_id=role.id, permission_code=permission))
    await db_session.commit()
    return role


def invite(email: str, **access) -> dict:
    return {"name": email.split("@")[0], "email": email, **access}


@pytest.mark.asyncio
async def test_hr_invites_with_an_assignable_role_beyond_their_own_access(async_client, db_session):
    role = await make_role(db_session, "sde", ["identity.user.read", BEYOND_HR])
    hr = await make_user(db_session, "hr@example.com", grants=HR_GRANTS)
    act_as(hr.id)

    as_preset = await async_client.post(f"{API}/users", json=invite(
        "preset@example.com", role_assignments=[{"role_id": str(role.id)}],
    ))
    assert as_preset.status_code == 201, as_preset.text

    # What the console sends: the preset, and its permissions tagged with the role.
    as_console = await async_client.post(f"{API}/users", json=invite(
        "console@example.com",
        role_assignments=[{"role_id": str(role.id)}],
        permissions=[{"code": code, "source_role_code": "sde"} for code in ("identity.user.read", BEYOND_HR)],
    ))
    assert as_console.status_code == 201, as_console.text
    granted = await async_client.get(f"{API}/users/{as_console.json()['id']}/permissions")
    assert BEYOND_HR in {p["code"] for p in granted.json()["permissions"]}


@pytest.mark.asyncio
async def test_admin_role_and_one_off_permissions_still_cannot_escalate(async_client, db_session):
    admin = await make_role(db_session, "admin-like", [BEYOND_HR], assignable_by_people=False)
    sde = await make_role(db_session, "sde", ["identity.user.read"])
    hr = await make_user(db_session, "hr@example.com", grants=HR_GRANTS)
    act_as(hr.id)

    as_admin = await async_client.post(f"{API}/users", json=invite(
        "a@example.com", role_assignments=[{"role_id": str(admin.id)}],
    ))
    assert as_admin.status_code == 403

    one_off = await async_client.post(f"{API}/users", json=invite(
        "b@example.com", permissions=[{"code": BEYOND_HR}],
    ))
    assert one_off.status_code == 403

    # Naming a role that doesn't hold the permission doesn't make it a preset grant.
    false_tag = await async_client.post(f"{API}/users", json=invite(
        "c@example.com", permissions=[{"code": BEYOND_HR, "source_role_code": "sde"}],
    ))
    assert false_tag.status_code == 403

    # A preset limited to the user's own records must not carry a broader one-off grant with it.
    widened = await async_client.post(f"{API}/users", json=invite(
        "d@example.com",
        role_assignments=[{"role_id": str(sde.id), "self_only": True}],
        permissions=[{"code": "identity.user.read", "source_role_code": "sde", "self_only": True},
                     {"code": BEYOND_HR}],
    ))
    assert widened.status_code == 403


@pytest.mark.asyncio
async def test_assignable_role_only_within_the_scope_hr_manages(async_client, db_session):
    units = await make_units(async_client)
    a_id = uuid.UUID(units["DEPT-A"])
    role = await make_role(db_session, "sde", [BEYOND_HR])
    lead = await make_user(db_session, "lead@example.com", home_unit_id=a_id, grants=[
        ("identity.user.read", a_id, False),
        ("identity.user.create", a_id, False),
        ("identity.user_permission.manage", a_id, False),
        ("identity.org_unit.read", a_id, False),
    ])
    act_as(lead.id)

    company_wide = await async_client.post(f"{API}/users", json=invite(
        "x@example.com", home_unit_id=str(a_id), role_assignments=[{"role_id": str(role.id)}],
    ))
    assert company_wide.status_code == 403

    in_unit = await async_client.post(f"{API}/users", json=invite(
        "y@example.com", home_unit_id=str(a_id),
        role_assignments=[{"role_id": str(role.id), "scope_unit_id": str(a_id)}],
    ))
    assert in_unit.status_code == 201, in_unit.text


@pytest.mark.asyncio
async def test_hr_assigns_revokes_and_replaces_assignable_roles_on_existing_users(async_client, db_session):
    role = await make_role(db_session, "sde", [BEYOND_HR])
    person = await make_user(db_session, "person@example.com")
    hr = await make_user(db_session, "hr@example.com", grants=HR_GRANTS)
    act_as(hr.id)

    assigned = await async_client.post(f"{API}/role-assignments", json={
        "user_id": str(person.id), "role_id": str(role.id), "reason": "Joined as SDE",
    })
    assert assigned.status_code == 201, assigned.text

    revoked = await async_client.delete(
        f"{API}/role-assignments/{assigned.json()['id']}", params={"reason": "Moved"}
    )
    assert revoked.status_code == 204, revoked.text

    replaced = await async_client.put(f"{API}/users/{person.id}/permissions", json={
        "permissions": [{"code": BEYOND_HR, "source_role_code": "sde"}],
        "role_assignments": [{"role_id": str(role.id)}],
        "reason": "Back to SDE",
    })
    assert replaced.status_code == 200, replaced.text

    cleared = await async_client.put(f"{API}/users/{person.id}/permissions", json={
        "permissions": [], "role_assignments": [], "reason": "Left the team",
    })
    assert cleared.status_code == 200, cleared.text


@pytest.mark.asyncio
async def test_roles_gain_permissions_only_from_someone_holding_them_company_wide(async_client, db_session):
    role = await make_role(db_session, "sde", [BEYOND_HR])
    hr = await make_user(db_session, "hr@example.com", grants=HR_GRANTS)
    act_as(hr.id)

    created = await async_client.post(f"{API}/roles", json={
        "code": "sneaky", "name": "Sneaky", "permissions": [BEYOND_HR],
    })
    assert created.status_code == 403

    added = await async_client.put(
        f"{API}/roles/{role.id}/permissions",
        json={"permissions": [BEYOND_HR, "identity.user.update"]}, headers={"If-Match": '"1"'},
    )
    assert added.status_code == 403

    # What the role already has may stay; HR adds only what they hold.
    kept = await async_client.put(
        f"{API}/roles/{role.id}/permissions",
        json={"permissions": [BEYOND_HR, "identity.user.read"]}, headers={"If-Match": '"1"'},
    )
    assert kept.status_code == 200, kept.text

    own = await async_client.post(f"{API}/roles", json={
        "code": "reader", "name": "Reader", "permissions": ["identity.user.read"],
    })
    assert own.status_code == 201, own.text
