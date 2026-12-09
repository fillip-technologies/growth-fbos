"""Access changes are recorded in the audit trail (gap plan F3): roles made and changed, roles
granted and revoked, a user's permissions replaced or given on invitation."""
import uuid

import pytest

from models.rbac import Role
from services.audit_client import audit_client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

API = "/api/identity/v1"


@pytest.fixture
def recorded(monkeypatch) -> list[dict]:
    events: list[dict] = []

    def record(organization_id, **event):
        events.append({"organization_id": organization_id, **event})

    monkeypatch.setattr(audit_client, "record", record)
    return events


def changes(event: dict) -> dict:
    return {field: (old, new) for field, old, new in event["changes"]}


@pytest.mark.asyncio
async def test_a_role_made_and_changed_is_recorded(async_client, recorded):
    res = await async_client.post(f"{API}/roles", json={"code": "auditor", "name": "Auditor", "permissions": ["identity.user.read"]})
    assert res.status_code == 201, res.text
    role = res.json()
    res = await async_client.put(
        f"{API}/roles/{role['id']}/permissions", json={"permissions": ["identity.org_unit.read"]}, headers={"If-Match": '"1"'}
    )
    assert res.status_code == 200, res.text

    made, changed = recorded
    assert (made["category"], made["event_type"], made["subject_id"]) == ("access", "role.created", uuid.UUID(role["id"]))
    assert made["organization_id"] == TEST_ORG_ID and made["actor_id"] == TEST_USER_ID
    assert changes(made)["permissions"] == (None, ["identity.user.read"])
    assert changed["event_type"] == "role.permissions_changed"
    assert changes(changed)["permissions"] == (["identity.user.read"], ["identity.org_unit.read"])


@pytest.mark.asyncio
async def test_granting_and_revoking_a_role_is_recorded(async_client, db_session, recorded):
    role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="viewer", name="Viewer", version=1)
    db_session.add(role)
    await db_session.commit()
    await async_client.put(f"{API}/roles/{role.id}/permissions", json={"permissions": ["identity.user.read"]}, headers={"If-Match": '"1"'})
    user = (await async_client.post(f"{API}/users", json={"name": "V", "email": "v@example.com"})).json()

    res = await async_client.post(f"{API}/role-assignments", json={"user_id": user["id"], "role_id": str(role.id), "reason": "joins"})
    assert res.status_code == 201, res.text
    res = await async_client.delete(f"{API}/role-assignments/{res.json()['id']}", params={"reason": "left the team"})
    assert res.status_code == 204

    granted, revoked = [e for e in recorded if e["event_type"] in ("role.granted", "role.revoked")]
    assert granted["subject_id"] == uuid.UUID(user["id"])
    assert changes(granted)["role"] == (None, "viewer")
    assert changes(granted)["permissions_added"] == (None, ["identity.user.read"])
    assert changes(revoked)["role"] == ("viewer", None)
    assert changes(revoked)["permissions_removed"] == (["identity.user.read"], None)
    assert changes(revoked)["reason"] == (None, "left the team")


@pytest.mark.asyncio
async def test_replacing_a_users_permissions_is_recorded_only_when_something_changes(async_client, recorded):
    user = (await async_client.post(f"{API}/users", json={"name": "P", "email": "p@example.com"})).json()
    body = {"permissions": [{"code": "identity.user.read"}], "reason": "needs the directory"}
    res = await async_client.put(f"{API}/users/{user['id']}/permissions", json=body)
    assert res.status_code == 200, res.text
    await async_client.put(f"{API}/users/{user['id']}/permissions", json=body)

    [event] = [e for e in recorded if e["event_type"] == "user.permissions_changed"]
    assert event["subject_id"] == uuid.UUID(user["id"]) and event["subject_label"] == "P"
    assert changes(event)["permissions_added"] == (None, ["identity.user.read"])
    assert changes(event)["reason"] == (None, "needs the directory")


@pytest.mark.asyncio
async def test_access_given_on_invitation_is_recorded(async_client, recorded):
    res = await async_client.post(f"{API}/users", json={"name": "I", "email": "i@example.com", "permissions": [{"code": "identity.user.read"}]})
    assert res.status_code == 201, res.text
    [event] = [e for e in recorded if e["event_type"] == "user.permissions_changed"]
    assert changes(event)["permissions_added"] == (None, ["identity.user.read"])


@pytest.mark.asyncio
async def test_a_user_invited_without_access_records_nothing(async_client, recorded):
    await async_client.post(f"{API}/users", json={"name": "N", "email": "n@example.com"})
    assert recorded == []
