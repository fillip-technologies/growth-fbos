"""Other services record actions in the audit trail (gap plan F3); people with audit access read them back."""
import uuid

import pytest

from config import settings
import permissions
from services.audit import row_hash
from models.audit import AuditEvent
from sqlalchemy import select
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

INTAKE = f"{BASE}/internal/audit-events"
EVENTS = f"{BASE}/audit/events"


def event(**overrides):
    body = {
        "id": str(uuid.uuid4()),
        "organization_id": str(TEST_ORG_ID),
        "occurred_at": "2026-12-08T10:15:00Z",
        "category": "approvals",
        "source_service": "control",
        "event_type": "approval.decided",
        "action": "approve",
        "actor_id": str(TEST_USER_ID),
        "actor_name": "Asha Rao",
        "subject_type": "people.leave_request",
        "subject_id": str(uuid.uuid4()),
        "subject_label": "Leave: Priya S., 3 days",
        "changes": [{"field": "decision", "old": None, "new": "approve"}],
    }
    body.update(overrides)
    return body


async def test_recorded_events_are_read_back(client_as):
    client = client_as()
    sent = event()
    res = await client.post(INTAKE, json={"events": [sent]})
    assert res.status_code == 200, res.text
    assert res.json() == {"stored": 1, "already_stored": 0}

    res = await client_as(permissions.AUDIT_READ).get(EVENTS, params={"category": "approvals"})
    assert res.status_code == 200, res.text
    [row] = res.json()["data"]
    assert row["id"] == sent["id"]
    assert row["actor"] == {"type": "user", "id": str(TEST_USER_ID), "name": "Asha Rao"}
    assert row["subject"]["label"] == "Leave: Priya S., 3 days"
    assert row["changes"] == [{"field": "decision", "old": None, "new": "approve"}]


async def test_a_retried_send_is_stored_once(client_as, db_session):
    client = client_as()
    sent = event()
    await client.post(INTAKE, json={"events": [sent]})
    res = await client.post(INTAKE, json={"events": [sent, sent, event()]})
    assert res.json() == {"stored": 1, "already_stored": 2}
    rows = (await db_session.execute(select(AuditEvent))).scalars().all()
    assert len(rows) == 2


async def test_rows_carry_a_hash_of_what_was_stored(client_as, db_session):
    await client_as().post(INTAKE, json={"events": [event()]})
    stored = (await db_session.execute(select(AuditEvent))).scalars().one()
    assert stored.row_hash and stored.row_hash == row_hash(stored)
    stored.action = "reject"
    assert row_hash(stored) != stored.row_hash


async def test_each_company_reads_only_its_own(client_as):
    await client_as().post(INTAKE, json={"events": [event(organization_id=str(OTHER_ORG_ID))]})
    res = await client_as(permissions.AUDIT_READ).get(EVENTS)
    assert res.json()["data"] == []


async def test_bad_batches_are_refused(client_as):
    client = client_as()
    assert (await client.post(INTAKE, json={"events": []})).status_code == 422
    assert (await client.post(INTAKE, json={"events": [event(severity="loud")]})).status_code == 422
    assert (await client.post(INTAKE, json={"events": [event() for _ in range(101)]})).status_code == 422


async def test_intake_needs_the_internal_token(client_as, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "secret")
    client = client_as()
    assert (await client.post(INTAKE, json={"events": [event()]})).status_code == 403
    res = await client.post(INTAKE, json={"events": [event()]}, headers={"X-FBOS-Internal-Token": "secret"})
    assert res.status_code == 200, res.text
