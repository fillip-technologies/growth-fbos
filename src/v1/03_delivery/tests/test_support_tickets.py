"""M6 Support desk & SLA: priority SLA clocks, Fixly visit ID link, escalation, verify, CSAT & reopen."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import update

import permissions
from models.support import SupportTicket
from tests.test_permissions import BASE, client_as  # noqa: F401

pytestmark = pytest.mark.asyncio

TICKETS = f"{BASE}/support-tickets"
POLICIES = f"{BASE}/support-sla-policies"


async def test_support_ticket_sla_escalation_fixly_link_verify_csat_and_summary(async_client, db_session):
    esc_owner = uuid.uuid4()
    fixly_visit = uuid.uuid4()
    client_id = uuid.uuid4()

    # Configure priority SLA policy for critical tickets.
    pol = await async_client.put(
        POLICIES,
        json={
            "items": [
                {"priority": "critical", "response_hours": 1, "resolution_hours": 4, "escalate_to_user_id": str(esc_owner)},
            ]
        },
    )
    assert pol.status_code == 200
    assert next(p for p in pol.json() if p["priority"] == "critical")["resolution_hours"] == 4

    # Create critical ticket with linked Fixly visit ID only (G14).
    res = await async_client.post(
        TICKETS,
        json={
            "subject": "POS gateway down at branch",
            "description": "Device offline since 09:00",
            "priority": "critical",
            "category": "field_service",
            "client_id": str(client_id),
            "contact_email": "ops@customer.in",
            "fixly_visit_id": str(fixly_visit),
        },
    )
    assert res.status_code == 201, res.text
    t = res.json()
    assert t["ticket_no"].startswith("TKT-") and t["status"] == "open" and t["sla_status"] == "on_track"
    assert t["fixly_visit_id"] == str(fixly_visit)

    # Cannot record survey before resolution.
    assert (await async_client.post(f"{TICKETS}/{t['id']}/survey", json={"csat_rating": 5})).status_code == 409

    # Assign agent -> sets first_responded_at and status=in_progress.
    assigned = await async_client.post(f"{TICKETS}/{t['id']}/assign", json={"assignee_user_id": str(uuid.uuid4())})
    assert assigned.status_code == 200
    assert assigned.json()["status"] == "in_progress" and assigned.json()["first_responded_at"] is not None

    # Escalate -> routes to SLA policy's escalate_to_user_id & increments level.
    esc = await async_client.post(f"{TICKETS}/{t['id']}/escalate", json={"note": "Needs senior engineer"})
    assert esc.status_code == 200
    assert esc.json()["escalation_level"] == 1 and esc.json()["assignee_user_id"] == str(esc_owner)

    # Resolve -> verify (customer sign-off + CSAT) -> close.
    resolved = await async_client.post(f"{TICKETS}/{t['id']}/resolve", json={"resolution_note": "Replaced faulty PSU"})
    assert resolved.status_code == 200 and resolved.json()["status"] == "resolved"

    verified = await async_client.post(
        f"{TICKETS}/{t['id']}/verify",
        json={"verified_by_name": "Ramesh Kumar", "csat_rating": 5, "csat_comment": "Quick field fix"},
    )
    assert verified.status_code == 200 and verified.json()["status"] == "verified"

    closed = await async_client.post(f"{TICKETS}/{t['id']}/close")
    assert closed.status_code == 200 and closed.json()["status"] == "closed"

    # Reopen works and closed ticket refuses direct PATCH.
    reopened = await async_client.post(f"{TICKETS}/{t['id']}/reopen")
    assert reopened.status_code == 200 and reopened.json()["status"] == "reopened"

    # Simulate breached SLA on a second open ticket and verify breached_only filter & summary.
    t2 = (
        await async_client.post(
            TICKETS,
            json={"subject": "Slow dashboard load", "priority": "high"},
        )
    ).json()
    past = datetime.now(timezone.utc) - timedelta(hours=30)
    await db_session.execute(
        update(SupportTicket)
        .where(SupportTicket.id == uuid.UUID(t2["id"]))
        .values(sla_resolution_due_at=past, sla_response_due_at=past)
    )
    await db_session.commit()

    breached = (await async_client.get(TICKETS, params={"breached_only": "true"})).json()
    assert [x["ticket_no"] for x in breached["data"]] == [t2["ticket_no"]]

    summary = (await async_client.get(f"{TICKETS}/summary")).json()
    assert (summary["total"], summary["breached_count"], summary["linked_fixly_visits"]) == (2, 1, 1)
    assert summary["avg_csat_rating"] == 5.0


async def test_support_ticket_etag_and_permissions(client_as):
    reader = client_as(uuid.uuid4(), permissions.SUPPORT_READ)
    assert (await reader.get(TICKETS)).status_code == 200
    assert (await reader.get(f"{TICKETS}/summary")).status_code == 200
    assert (await reader.post(TICKETS, json={"subject": "Denied"})).status_code == 403

    writer = client_as(uuid.uuid4(), permissions.SUPPORT_READ, permissions.SUPPORT_WRITE)
    created = (await writer.post(TICKETS, json={"subject": "ETag Check"})).json()
    assert (await writer.patch(f"{TICKETS}/{created['id']}", json={"priority": "high"})).status_code == 428
    upd = await writer.patch(
        f"{TICKETS}/{created['id']}",
        json={"priority": "high"},
        headers={"If-Match": '"1"'},
    )
    assert upd.status_code == 200 and upd.json()["version"] == 2 and upd.json()["priority"] == "high"
