"""
A project's billing milestone reached (B2): delivery's /internal/billing-milestones/reached makes the
contract's matching planned payments ready to bill and tells whoever bills; and billing can point a
planned milestone payment at the project's milestone code.
"""
from datetime import date
from typing import AsyncGenerator
import json
import uuid

import httpx
import pytest
import pytest_asyncio

from config import settings
from models.billing import BillingSchedule, BillingScheduleLine
from models.contract import Contract
import permissions
from services.notification_client import notification_client
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
REACHED = f"{BASE}/internal/billing-milestones/reached"
BILLER = uuid.UUID("0191f3a2-0099-7099-8099-000000000b11")


@pytest_asyncio.fixture
async def sent() -> AsyncGenerator[list[dict], None]:
    captured: list[dict] = []

    def communication(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "recipients": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(communication), base_url="http://communication") as http:
        notification_client.start(http, "internal-secret")
        yield captured
        await notification_client.drain()
        notification_client.stop()


async def schedule_with(db_session, *lines: dict, org_id: uuid.UUID = TEST_ORG_ID) -> tuple[Contract, list[BillingScheduleLine]]:
    contract = Contract(
        organization_id=org_id, client_id=uuid.uuid4(), contract_no="CT-0007", contract_type="project",
        status="active", start_date=date(2026, 12, 1),
    )
    db_session.add(contract)
    await db_session.flush()
    schedule = BillingSchedule(organization_id=org_id, context_id=contract.id, client_id=contract.client_id, currency="INR")
    db_session.add(schedule)
    await db_session.flush()
    rows = [
        BillingScheduleLine(schedule_id=schedule.id, seq=seq, amount=values.pop("amount", 10000), **values)
        for seq, values in enumerate(lines, start=1)
    ]
    db_session.add_all(rows)
    await db_session.commit()
    return contract, rows


def reached(contract: Contract, **overrides) -> dict:
    return {
        "organization_id": str(contract.organization_id), "contract_id": str(contract.id), "work_unit_id": str(uuid.uuid4()),
        "milestone_type": "milestone", "milestone_code": "DESIGN", "reached_on": "2026-12-10", **overrides,
    }


async def statuses(db_session, rows: list[BillingScheduleLine]) -> list[str]:
    for row in rows:
        await db_session.refresh(row)
    return [row.status for row in rows]


async def test_a_reached_milestone_makes_its_planned_payment_ready_and_tells_billing(async_client, db_session, fake_identity, sent):
    fake_identity.allowed = {BILLER: "Bina Biller"}
    contract, rows = await schedule_with(
        db_session,
        {"milestone_type": "milestone", "milestone_code": " design ", "amount": 25000},  # matched trimmed, any case
        {"milestone_type": "milestone", "milestone_code": "GO-LIVE"},
        {"milestone_type": "advance"},
        {"milestone_type": "on_completion"},
    )
    res = await async_client.post(REACHED, json=reached(contract))
    assert res.status_code == 200, res.text
    [line] = res.json()["data"]
    assert (line["id"], line["status"], line["billable"], line["version"]) == (str(rows[0].id), "ready", True, 2)
    assert await statuses(db_session, rows) == ["ready", "planned", "planned", "planned"]

    await notification_client.drain()
    [notice] = sent
    assert fake_identity.asked[-1] == (permissions.BILLING_SCHEDULE_WRITE, None)
    assert notice["recipients_by_role"] == {"owner": [str(BILLER)]}
    assert notice["data"]["payments"] >= 1 and notice["data"]["link"].startswith("/contracts/")
    assert notice["title"] == "Payment ready to bill: CT-0007"
    assert notice["body"] == "Milestone DESIGN was reached on 10 Dec 2026. 1 payment of 25,000.00 INR can be invoiced now."
    assert (notice["action_url"], notice["subject"]) == (f"/contracts/{contract.id}", {"type": "contract", "id": str(contract.id)})


async def test_the_same_milestone_again_changes_nothing_and_tells_nobody(async_client, db_session, sent):
    contract, rows = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    assert len((await async_client.post(REACHED, json=reached(contract))).json()["data"]) == 1
    again = await async_client.post(REACHED, json=reached(contract))
    assert (again.status_code, again.json()["data"]) == (200, [])
    await db_session.refresh(rows[0])
    assert (rows[0].status, rows[0].version) == ("ready", 2)
    await notification_client.drain()
    assert len(sent) == 1


async def test_ready_invoiced_and_cancelled_payments_are_left_alone(async_client, db_session):
    contract, rows = await schedule_with(
        db_session,
        *({"milestone_type": "milestone", "milestone_code": "DESIGN", "status": status} for status in ("ready", "invoiced", "cancelled")),
    )
    res = await async_client.post(REACHED, json=reached(contract))
    assert res.json()["data"] == []
    assert await statuses(db_session, rows) == ["ready", "invoiced", "cancelled"]


async def test_no_matching_code_or_another_organizations_contract_changes_nothing(async_client, db_session, sent):
    contract, rows = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    assert (await async_client.post(REACHED, json=reached(contract, milestone_code="WIRES"))).json()["data"] == []
    elsewhere = await async_client.post(REACHED, json=reached(contract, organization_id=str(uuid.uuid4())))
    assert elsewhere.json()["data"] == []
    no_schedule = await async_client.post(REACHED, json={**reached(contract), "contract_id": str(uuid.uuid4())})
    assert (no_schedule.status_code, no_schedule.json()["data"]) == (200, [])
    assert await statuses(db_session, rows) == ["planned"]
    await notification_client.drain()
    assert sent == []


async def test_a_completed_project_makes_the_on_completion_payments_ready(async_client, db_session, sent):
    contract, rows = await schedule_with(
        db_session,
        {"milestone_type": "milestone", "milestone_code": "DESIGN"},
        {"milestone_type": "on_completion", "amount": 4000},
        {"milestone_type": "on_completion", "amount": 6000},
    )
    res = await async_client.post(REACHED, json=reached(contract, milestone_type="on_completion", milestone_code=None))
    assert [line["id"] for line in res.json()["data"]] == [str(rows[1].id), str(rows[2].id)]
    assert await statuses(db_session, rows) == ["planned", "ready", "ready"]
    await notification_client.drain()
    [notice] = sent
    assert notice["body"] == "The project was completed on 10 Dec 2026. 2 payments of 10,000.00 INR can be invoiced now."


async def test_identity_down_still_marks_the_payment_ready(async_client, db_session, fake_identity, sent):
    from exceptions import PeopleUnavailableError

    async def down(*args, **kwargs):
        raise PeopleUnavailableError()

    fake_identity.people = down
    contract, rows = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    res = await async_client.post(REACHED, json=reached(contract))
    assert (res.status_code, len(res.json()["data"])) == (200, 1)
    await notification_client.drain()
    assert sent == []


async def test_a_milestone_needs_its_code(async_client, db_session):
    contract, _ = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    for code in (None, "  "):
        assert (await async_client.post(REACHED, json=reached(contract, milestone_code=code))).status_code == 422
    assert (await async_client.post(REACHED, json=reached(contract, milestone_type="date"))).status_code == 422


async def test_only_other_services_may_call_it(async_client, db_session, monkeypatch):
    contract, _ = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    assert (await async_client.post(REACHED, json=reached(contract))).status_code == 403
    ok = await async_client.post(REACHED, json=reached(contract), headers={"X-FBOS-Internal-Token": "s3cret"})
    assert ok.status_code == 200


# --- Billing points a payment at the project's milestone -------------------------------------


def line_path(row: BillingScheduleLine) -> str:
    return f"{BASE}/billing-schedules/{row.schedule_id}/lines/{row.id}"


async def test_billing_sets_the_milestone_code_of_a_planned_milestone_payment(async_client, db_session):
    contract, [row] = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": None})
    res = await async_client.patch(line_path(row), json={"milestone_code": "  WIRES "}, headers={"If-Match": '"1"'})
    assert res.status_code == 200, res.text
    assert (res.json()["milestone_code"], res.json()["status"], res.json()["version"]) == ("WIRES", "planned", 2)
    assert res.headers["ETag"] == '"2"'

    # The project's milestone now finds it.
    assert len((await async_client.post(REACHED, json=reached(contract, milestone_code="wires"))).json()["data"]) == 1


async def test_the_milestone_code_changes_only_on_a_planned_milestone_payment(async_client, db_session):
    _, [ready, advance] = await schedule_with(
        db_session,
        {"milestone_type": "milestone", "milestone_code": "DESIGN", "status": "ready"},
        {"milestone_type": "advance"},
    )
    refused = await async_client.patch(line_path(ready), json={"milestone_code": "WIRES"}, headers={"If-Match": '"1"'})
    assert (refused.status_code, refused.json()["detail"]["code"], refused.json()["detail"]["meta"]) == (
        409, "SCHEDULE_LINE_NOT_PLANNED", {"status": "ready"},
    )
    not_milestone = await async_client.patch(line_path(advance), json={"milestone_code": "WIRES"}, headers={"If-Match": '"1"'})
    assert (not_milestone.status_code, not_milestone.json()["detail"]["code"]) == (422, "SCHEDULE_LINE_NOT_MILESTONE")
    await db_session.refresh(ready)
    assert ready.milestone_code == "DESIGN"


async def test_a_line_change_needs_something_to_change(async_client, db_session):
    _, [row] = await schedule_with(db_session, {"milestone_type": "milestone", "milestone_code": "DESIGN"})
    for body in ({}, {"milestone_code": "   "}, {"milestone_code": "x" * 101}):
        assert (await async_client.patch(line_path(row), json=body, headers={"If-Match": '"1"'})).status_code == 422
    # The status alone still works as before.
    res = await async_client.patch(line_path(row), json={"status": "ready"}, headers={"If-Match": '"1"'})
    assert (res.status_code, res.json()["status"]) == (200, "ready")

