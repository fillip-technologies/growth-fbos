"""
Billing milestones reached (the `billing_milestones` setting, B2): accepting a billing milestone of a
project made from a contract, or completing such a project, tells revenue through the outbox, so the
contract's matching payment becomes ready to bill. Nothing goes with the setting off, without a
contract, or for a milestone that doesn't bill.
"""
from datetime import date, datetime, timedelta, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.outbox import OutboxEvent
from services.billing_milestones import BILLING_MILESTONE_REACHED
from services.outbox_worker import ACTIVITIES_PATH, BILLING_MILESTONES_PATH, send_pending
from tests.conftest import TEST_ORG_ID, FakePeopleDirectory
from tests.test_notifications import FakeCommunication, add_event, stored
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio

ACCEPTED_ON = date(2026, 12, 10)


async def switch_on(client, on: bool = True) -> None:
    current = await ok(await client.get(f"{BASE}/settings"))
    await ok(await client.patch(f"{BASE}/settings", json={"billing_milestones": on}, headers=if_match(current)))


async def sent_to_revenue(db_session: AsyncSession) -> list[OutboxEvent]:
    rows = await db_session.execute(
        select(OutboxEvent).where(OutboxEvent.event_type == BILLING_MILESTONE_REACHED).order_by(OutboxEvent.created_at)
    )
    return list(rows.scalars().all())


async def add_milestone(client, work_unit_id: str, code: str = "M1", **overrides) -> dict:
    body = {"code": code, "name": "Design signed off", "planned_date": ACCEPTED_ON.isoformat(), "is_billing_milestone": True, **overrides}
    return await ok(await client.post(f"{BASE}/work-units/{work_unit_id}/milestones", json=body), 201)


async def accept(client, milestone: dict) -> dict:
    submitted = await ok(await client.post(f"{BASE}/milestones/{milestone['id']}/submit", json={"deliverable_document_ids": []}, headers={"If-Match": '"1"'}))
    return await ok(await client.post(
        f"{BASE}/milestones/{submitted['id']}/accept",
        json={"accepted_by_name": "Priya Rao", "accepted_on": ACCEPTED_ON.isoformat()},
        headers={"If-Match": '"1"'},
    ))


async def contract_project(client, contract_id: uuid.UUID | None = None, **overrides) -> dict:
    return await create_project(client, contract_id=str(contract_id or uuid.uuid4()), **overrides)


async def change_status(client, project: dict, to_status: str) -> dict:
    return await ok(await client.post(
        f"{BASE}/work-units/{project['id']}/status", json={"to_status": to_status, "reason": "Moving on"}, headers=if_match(project),
    ))


async def test_the_setting_is_off_until_turned_on(async_client):
    assert (await ok(await async_client.get(f"{BASE}/settings")))["billing_milestones"] is False
    await switch_on(async_client)
    assert (await ok(await async_client.get(f"{BASE}/settings")))["billing_milestones"] is True


async def test_nothing_is_sent_while_the_setting_is_off(async_client, db_session):
    project = await contract_project(async_client)
    await accept(async_client, await add_milestone(async_client, project["id"]))
    assert await sent_to_revenue(db_session) == []


async def test_an_accepted_billing_milestone_is_sent_once(async_client, db_session):
    await switch_on(async_client)
    contract_id = uuid.uuid4()
    project = await contract_project(async_client, contract_id)
    milestone = await accept(async_client, await add_milestone(async_client, project["id"], code="DESIGN"))
    assert milestone["status"] == "completed"

    [row] = await sent_to_revenue(db_session)
    assert (row.destination, row.organization_id) == ("revenue", TEST_ORG_ID)
    assert row.payload == {
        "contract_id": str(contract_id), "work_unit_id": project["id"], "milestone_code": "DESIGN",
        "milestone_type": "milestone", "reached_on": ACCEPTED_ON.isoformat(),
    }


async def test_a_milestone_awaiting_the_clients_acceptance_is_sent_too(async_client, db_session):
    await switch_on(async_client)
    project = await contract_project(async_client)
    milestone = await accept(async_client, await add_milestone(async_client, project["id"], requires_client_acceptance=True))
    assert milestone["status"] == "accepted"
    [row] = await sent_to_revenue(db_session)
    assert row.payload["milestone_code"] == "M1"


async def test_a_milestone_that_doesnt_bill_or_a_project_without_a_contract_sends_nothing(async_client, db_session):
    await switch_on(async_client)
    with_contract = await contract_project(async_client)
    await accept(async_client, await add_milestone(async_client, with_contract["id"], is_billing_milestone=False))
    without_contract = await create_project(async_client)
    await accept(async_client, await add_milestone(async_client, without_contract["id"]))
    assert await sent_to_revenue(db_session) == []


async def test_a_workstreams_milestone_is_sent_for_its_projects_contract(async_client, db_session):
    await switch_on(async_client)
    contract_id = uuid.uuid4()
    project = await contract_project(async_client, contract_id)
    workstream = await create_project(async_client, name="Design stream", parent_work_unit_id=project["id"])
    await accept(async_client, await add_milestone(async_client, workstream["id"], code="WIRES"))
    [row] = await sent_to_revenue(db_session)
    assert (row.payload["contract_id"], row.payload["work_unit_id"], row.payload["milestone_code"]) == (
        str(contract_id), project["id"], "WIRES",
    )


async def test_completing_a_contracts_project_sends_on_completion(async_client, db_session):
    await switch_on(async_client)
    contract_id = uuid.uuid4()
    project = await change_status(async_client, await contract_project(async_client, contract_id), "active")
    completed = await change_status(async_client, project, "completed")
    [row] = await sent_to_revenue(db_session)
    assert row.payload == {
        "contract_id": str(contract_id), "work_unit_id": project["id"], "milestone_code": None,
        "milestone_type": "on_completion", "reached_on": completed["actual_end"],
    }

    # Closing it afterwards sends nothing more.
    await change_status(async_client, completed, "closed")
    assert len(await sent_to_revenue(db_session)) == 1


async def test_completing_a_project_sends_nothing_with_the_setting_off_or_no_contract(async_client, db_session):
    await change_status(async_client, await change_status(async_client, await contract_project(async_client), "active"), "completed")
    await switch_on(async_client)
    await change_status(async_client, await change_status(async_client, await create_project(async_client), "active"), "completed")
    assert await sent_to_revenue(db_session) == []


# --- The worker sends them to revenue ------------------------------------------------------


NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def sessions(test_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


class FakeRevenue(FakeCommunication):
    """Records the path each event went to, besides what FakeCommunication keeps."""

    def __init__(self, *statuses: int) -> None:
        super().__init__(*statuses)
        self.paths: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return super().handle(request)


def reached(**values) -> dict:
    return {
        "destination": "revenue",
        "event_type": BILLING_MILESTONE_REACHED,
        "payload": {"contract_id": str(uuid.uuid4()), "work_unit_id": str(uuid.uuid4()), "milestone_code": "M1",
                    "milestone_type": "milestone", "reached_on": "2026-12-10"},
        **values,
    }


async def run(sessions, revenue: FakeRevenue) -> None:
    communication = FakeCommunication()
    async with communication.client() as http, revenue.client() as revenue_http:
        await send_pending(sessions, http, "secret", FakePeopleDirectory(), now=NOW, revenue=revenue_http)


async def test_the_worker_sends_it_to_revenues_billing_milestones_route(sessions):
    event_id = await add_event(sessions, **reached(created_at=NOW - timedelta(days=3)))  # an old one still counts
    revenue = FakeRevenue()
    await run(sessions, revenue)
    [(payload, headers)] = revenue.received
    assert revenue.paths == [BILLING_MILESTONES_PATH]
    assert (payload["organization_id"], payload["source_event_id"], headers["X-FBOS-Internal-Token"]) == (
        str(TEST_ORG_ID), str(event_id), "secret",
    )
    assert (payload["milestone_type"], payload["milestone_code"]) == ("milestone", "M1")
    assert (await stored(sessions, event_id)).status == "sent"


async def test_activities_still_go_to_the_activities_route(sessions):
    await add_event(sessions, destination="revenue", event_type="delivery.task.logged_as_activity.v1", payload={"summary": "x"})
    revenue = FakeRevenue()
    await run(sessions, revenue)
    assert revenue.paths == [ACTIVITIES_PATH]


async def test_revenue_down_or_without_the_route_is_tried_again(sessions):
    event_id = await add_event(sessions, **reached())
    await run(sessions, FakeRevenue(503))
    first = await stored(sessions, event_id)
    assert (first.status, first.attempts) == ("pending", 1)

    async with sessions() as session:
        (await session.get(OutboxEvent, event_id)).next_attempt_at = NOW - timedelta(minutes=1)
        await session.commit()
    await run(sessions, FakeRevenue(404))  # FastAPI's own 404 (no code): a revenue not deployed yet
    second = await stored(sessions, event_id)
    assert (second.status, second.attempts) == ("pending", 2)
