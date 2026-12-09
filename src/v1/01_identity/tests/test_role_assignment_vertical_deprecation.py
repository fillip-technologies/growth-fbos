"""Tests for C1.2: refuse new vertical-scoped role assignments; keep reading old ones and report their count."""

from datetime import datetime, timezone
import uuid

import pytest

from models.rbac import Role, RoleAssignment, RolePermission
from models.user import User
from models.user_permission import UserPermission
from models.vertical import Vertical
from services.rbac_service import rbac_service
from tests.conftest import TEST_CLIENT_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

API = "/api/identity/v1"


async def test_new_vertical_scoped_role_assignment_is_refused_with_422(async_client, db_session):
    role_res = await async_client.post(
        f"{API}/roles",
        json={"code": "vert_test", "name": "Vert Test", "permissions": ["identity.org_unit.read"]},
    )
    assert role_res.status_code == 201, role_res.json()
    role_id = role_res.json()["id"]

    user_res = await async_client.post(
        f"{API}/users",
        json={"name": "Priya", "email": "priya.c12@example.com"},
    )
    assert user_res.status_code == 201, user_res.json()
    user_id = user_res.json()["id"]

    vert = Vertical(id=uuid.uuid4(), client_id=TEST_CLIENT_ID, code="infra", name="Infrastructure", status="active")
    db_session.add(vert)
    await db_session.commit()

    res = await async_client.post(
        f"{API}/role-assignments",
        json={
            "user_id": user_id,
            "role_id": role_id,
            "scope_vertical_id": str(vert.id),
            "reason": "Old style vertical scope",
        },
    )
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["errors"][0]["field"] == "scope_vertical_id"


async def test_existing_vertical_scoped_assignment_still_reads_works_revokes_and_counts(
    async_client, db_session
):
    vert = Vertical(id=uuid.uuid4(), client_id=TEST_CLIENT_ID, code="fin", name="Finance Line", status="active")
    role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="legacy_role", name="Legacy Role", is_system=False)
    user = User(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Rohan",
        email="rohan.legacy@example.test",
        user_type="employee",
        status="active",
    )
    db_session.add_all([vert, role, user])
    await db_session.flush()

    db_session.add(RolePermission(role_id=role.id, permission_code="identity.org_unit.read"))
    db_session.add(
        UserPermission(
            id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_id=user.id,
            permission_code="identity.org_unit.read",
            source_role_id=role.id,
            granted_by_id=TEST_USER_ID,
            granted_at=datetime.now(timezone.utc),
        )
    )
    assignment = RoleAssignment(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_id=user.id,
        role_id=role.id,
        scope_vertical_id=vert.id,
        self_only=False,
        reason="Pre-C1.2 vertical assignment",
        granted_by_id=TEST_USER_ID,
    )
    db_session.add(assignment)
    await db_session.commit()

    # 1. Existing assignment still reads with scope_vertical populated.
    listed = await async_client.get(f"{API}/role-assignments", params={"user_id": str(user.id)})
    assert listed.status_code == 200
    [row] = listed.json()["data"]
    assert row["id"] == str(assignment.id)
    assert row["scope_vertical"] == {"id": str(vert.id), "name": "Finance Line"}

    # 2. Effective grants for that user still work.
    grants = await async_client.get(f"{API}/internal/authz/grants", params={"user_id": str(user.id)})
    assert grants.status_code == 200
    assert any(g["permission"] == "identity.org_unit.read" for g in grants.json()["grants"])

    # 3. Internal report exposes the count of legacy vertical-scoped assignments.
    report_res = await async_client.get(f"{API}/internal/role-assignments/vertical-scoped-count")
    assert report_res.status_code == 200
    report = report_res.json()
    assert report["total"] == 1
    assert report["by_organization"] == [{"organization_id": str(TEST_ORG_ID), "count": 1}]

    # 4. Revoking the legacy assignment removes it and drops the count to 0.
    revoke_res = await async_client.delete(
        f"{API}/role-assignments/{assignment.id}", params={"reason": "Migrating to org unit scope"}
    )
    assert revoke_res.status_code == 204
    after_report = await rbac_service.count_vertical_scoped_assignments(db_session)
    assert after_report.total == 0


async def test_vertical_scoped_count_endpoint_requires_internal_token(async_client, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "internal_service_token", "secret-token")
    assert (await async_client.get(f"{API}/internal/role-assignments/vertical-scoped-count")).status_code == 403
    assert (
        await async_client.get(
            f"{API}/internal/role-assignments/vertical-scoped-count",
            headers={"X-FBOS-Internal-Token": "secret-token"},
        )
    ).status_code == 200
