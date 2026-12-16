"""A7 Support ticket AMC linking: coverage lookup, SLA override, usage recording & outbox fallback."""
from datetime import datetime, timedelta, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from database.session import get_db_session
from main import app
from models.outbox import OutboxEvent
from services.outbox_worker import AMC_USAGE_RECORD, send_pending
from tests.conftest import TEST_ORG_ID, FakePeopleDirectory
from tests.test_notifications import FakeCommunication, stored
from tests.test_permissions import BASE

pytestmark = pytest.mark.asyncio

TICKETS = f"{BASE}/support-tickets"
POLICIES = f"{BASE}/support-sla-policies"
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


class _FakeRevenueHttp(FakeCommunication):
    def __init__(self, *statuses: int) -> None:
        super().__init__(*statuses)
        self.paths: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return super().handle(request)


async def test_ticket_links_amc_applies_sla_and_records_usage_on_resolve(async_client, fake_revenue, db_session):
    client_id = uuid.uuid4()
    amc = fake_revenue.add_amc(
        client_id=client_id,
        amc_no="AMC-2026-0042",
        kind="tickets",
        covered=True,
        over_limit=False,
        service_levels={"high": (2, 8, True), "medium": (6, 24, False)},
    )
    # Set contrasting org SLA policy for high priority (6h / 36h) to prove AMC SLA wins.
    pol = await async_client.put(
        POLICIES,
        json={"items": [{"priority": "high", "response_hours": 6, "resolution_hours": 36}]},
    )
    assert pol.status_code == 200

    res = await async_client.post(
        TICKETS,
        json={
            "subject": "Printer jam at front desk",
            "priority": "high",
            "category": "hardware",
            "client_id": str(client_id),
            "amc_id": str(amc.amc_id),
        },
    )
    assert res.status_code == 201, res.text
    ticket = res.json()
    assert ticket["amc_id"] == str(amc.amc_id)
    assert ticket["amc"] == {
        "id": str(amc.amc_id),
        "amc_no": "AMC-2026-0042",
        "covered": True,
        "over_limit": False,
    }
    created_at = datetime.fromisoformat(ticket["created_at"])
    resp_due = datetime.fromisoformat(ticket["sla_response_due_at"])
    res_due = datetime.fromisoformat(ticket["sla_resolution_due_at"])
    assert round((resp_due - created_at).total_seconds() / 3600) == 2
    assert round((res_due - created_at).total_seconds() / 3600) == 8

    # Update priority to medium -> AMC SLA for medium (6h / 24h) applies.
    upd = await async_client.patch(
        f"{TICKETS}/{ticket['id']}",
        json={"priority": "medium"},
        headers={"If-Match": '"1"'},
    )
    assert upd.status_code == 200, upd.text
    updated = upd.json()
    resp_due2 = datetime.fromisoformat(updated["sla_response_due_at"])
    res_due2 = datetime.fromisoformat(updated["sla_resolution_due_at"])
    assert round((resp_due2 - created_at).total_seconds() / 3600) == 6
    assert round((res_due2 - created_at).total_seconds() / 3600) == 24

    # Resolve -> calls revenue.record_amc_usage directly.
    resolved = await async_client.post(
        f"{TICKETS}/{ticket['id']}/resolve",
        json={"resolution_note": "Cleared roller"},
    )
    assert resolved.status_code == 200, resolved.text
    assert len(fake_revenue.amc_usage_calls) == 1
    call = fake_revenue.amc_usage_calls[0]
    assert call["amc_id"] == amc.amc_id
    assert call["kind"] == "tickets"
    assert call["source"] == "ticket"
    assert call["source_id"] == uuid.UUID(ticket["id"])
    assert call["quantity"] == 1.0

    # List filter by amc_id returns linked ticket only
    filtered = await async_client.get(TICKETS, params={"amc_id": str(amc.amc_id)})
    assert filtered.status_code == 200
    assert [row["id"] for row in filtered.json()["data"]] == [ticket["id"]]


async def test_ticket_amc_validation_errors_and_uncovered_fallback(async_client, fake_revenue):
    client_a = uuid.uuid4()
    client_b = uuid.uuid4()
    amc = fake_revenue.add_amc(
        client_id=client_a,
        amc_no="AMC-2026-0099",
        covered=False,
        reason="not_active",
        service_levels={"critical": (1, 2, True)},
    )

    missing = await async_client.post(
        TICKETS,
        json={"subject": "Missing AMC", "priority": "medium", "amc_id": str(uuid.uuid4())},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "AMC_NOT_FOUND"

    mismatch = await async_client.post(
        TICKETS,
        json={
            "subject": "Wrong client",
            "priority": "medium",
            "client_id": str(client_b),
            "amc_id": str(amc.amc_id),
        },
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["detail"]["code"] == "AMC_CLIENT_MISMATCH"

    # Uncovered AMC -> ticket still saves with covered=False, falls back to org/default SLA, does not deduct on resolve.
    pol = await async_client.put(
        POLICIES,
        json={"items": [{"priority": "critical", "response_hours": 3, "resolution_hours": 12}]},
    )
    assert pol.status_code == 200

    res = await async_client.post(
        TICKETS,
        json={
            "subject": "Expired contract",
            "priority": "critical",
            "client_id": str(client_a),
            "amc_id": str(amc.amc_id),
        },
    )
    assert res.status_code == 201, res.text
    t = res.json()
    assert t["amc"]["covered"] is False
    created_at = datetime.fromisoformat(t["created_at"])
    resp_due = datetime.fromisoformat(t["sla_response_due_at"])
    res_due = datetime.fromisoformat(t["sla_resolution_due_at"])
    assert round((resp_due - created_at).total_seconds() / 3600) == 3
    assert round((res_due - created_at).total_seconds() / 3600) == 12

    resolved = await async_client.post(f"{TICKETS}/{t['id']}/resolve", json={})
    assert resolved.status_code == 200
    assert fake_revenue.amc_usage_calls == []

    # Revenue unavailable -> 503 on create
    fake_revenue.unavailable = True
    down = await async_client.post(
        TICKETS,
        json={"subject": "Down check", "priority": "medium", "amc_id": str(amc.amc_id)},
    )
    assert down.status_code == 503
    assert down.json()["detail"]["code"] == "REVENUE_UNAVAILABLE"


async def test_resolve_queues_outbox_event_when_revenue_unreachable_and_worker_delivers(
    async_client, fake_revenue, db_session
):
    client_id = uuid.uuid4()
    amc = fake_revenue.add_amc(client_id=client_id, amc_no="AMC-2026-0777", kind="tickets", covered=True)

    res = await async_client.post(
        TICKETS,
        json={
            "subject": "Network drop",
            "priority": "medium",
            "client_id": str(client_id),
            "amc_id": str(amc.amc_id),
        },
    )
    assert res.status_code == 201
    ticket_id = res.json()["id"]

    # Simulate revenue failing at resolution time -> ticket resolves anyway and writes an outbox event.
    fake_revenue.amc_usage_unavailable = True
    resolved = await async_client.post(
        f"{TICKETS}/{ticket_id}/resolve",
        json={"resolution_note": "Reset switch"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    assert fake_revenue.amc_usage_calls == []

    events = (
        await db_session.execute(
            select(OutboxEvent).where(OutboxEvent.event_type == AMC_USAGE_RECORD)
        )
    ).scalars().all()
    assert len(events) == 1
    ev = events[0]
    assert ev.destination == "revenue"
    assert ev.payload["amc_id"] == str(amc.amc_id)
    assert ev.payload["source_id"] == ticket_id
    assert ev.payload["kind"] == "tickets"

    # Worker delivers to /api/revenue/v1/internal/amcs/{amc_id}/usage with exact InternalAmcUsageCreate fields.
    async_session_override = app.dependency_overrides[get_db_session]
    # Obtain the engine from db_session bind to run send_pending cleanly against the test DB.
    sessions = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
    comm = FakeCommunication()
    revenue_http = _FakeRevenueHttp()
    async with comm.client() as http, revenue_http.client() as rev_client:
        sent = await send_pending(
            sessions,
            http,
            "secret",
            FakePeopleDirectory(),
            now=datetime.now(timezone.utc) + timedelta(seconds=1),
            revenue=rev_client,
        )
    assert sent == 1
    assert revenue_http.paths == [f"/api/revenue/v1/internal/amcs/{amc.amc_id}/usage"]
    [(body, headers)] = revenue_http.received
    assert headers["X-FBOS-Internal-Token"] == "secret"
    assert body == {
        "organization_id": str(TEST_ORG_ID),
        "kind": "tickets",
        "quantity": 1,
        "source": "ticket",
        "source_id": ticket_id,
        "used_on": ev.payload["used_on"],
    }
    assert (await stored(sessions, ev.id)).status == "sent"
