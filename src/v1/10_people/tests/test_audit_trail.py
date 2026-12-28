"""Payroll runs and bank or ID details seen or changed go in the audit trail (gap plan F3): sent
once the change is saved, never for a change that was not, and never failing the action."""
import json
import uuid

import httpx
import pytest

from services.audit_client import audit_client, stage
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_worker_documents import BANK, make_worker

SALARY = {
    "currency": "INR", "basic_salary": 50000.0, "hra": 20000.0, "special_allowance": 10000.0,
    "pf_deduction": 1800.0, "pt_deduction": 200.0, "tds_tax": 5000.0, "gross_monthly": 80000.0,
    "annual_ctc": 960000.0, "effective_from": "2025-01-01", "is_current": True,
}


@pytest.fixture
def recorded():
    """Starts the client against a fake insight; yields the events it was sent and its answer."""
    events: list[dict] = []
    answer = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        events.extend(json.loads(request.content)["events"])
        return httpx.Response(answer["status"], json={})

    audit_client.start(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://insight"), "", "people")
    yield events, answer
    audit_client.stop()


@pytest.mark.asyncio
async def test_bank_details_added_seen_and_revealed_are_recorded(async_client, recorded):
    events, _ = recorded
    worker_id = await make_worker(async_client)
    base = f"/v1/workers/{worker_id}/bank-accounts"
    account = (await async_client.post(base, json=BANK)).json()
    await async_client.get(base)
    await async_client.get(f"{base}/{account['id']}/number")
    await audit_client.drain()

    assert [e["event_type"] for e in events] == ["bank_account.update", "bank_account.view", "bank_account.reveal"]
    for e in events:
        assert (e["category"], e["subject_type"], e["subject_id"]) == ("sensitive_access", "people.worker", worker_id)
        assert e["organization_id"] == str(TEST_ORG_ID) and e["actor_id"] == str(TEST_USER_ID)
        assert "50100123456789" not in json.dumps(e)
    assert events[2]["severity"] == "warning"


@pytest.mark.asyncio
async def test_payroll_runs_calculated_and_paid_are_recorded(async_client, recorded):
    events, _ = recorded
    worker_id = await make_worker(async_client)
    assert (await async_client.post("/api/people/v1/salary-structures", json={"worker_id": worker_id, **SALARY})).status_code == 201
    run = (await async_client.post("/api/people/v1/payroll/runs", json={"year": 2026, "month": 3})).json()
    assert (await async_client.post(f"/api/people/v1/payroll/runs/{run['id']}/approve")).status_code == 200
    assert (await async_client.post(f"/api/people/v1/payroll/runs/{run['id']}/disburse")).status_code == 200
    await audit_client.drain()

    calculated, approved, disbursed = [e for e in events if e["category"] == "payroll"]
    assert (calculated["event_type"], calculated["subject_id"], calculated["subject_label"]) == (
        "payroll_run.calculated", run["id"], run["payroll_code"]
    )
    assert approved["event_type"] == "payroll_run.approved"
    assert {c["field"]: c["old"] for c in approved["changes"]}["status"] == "calculated"
    assert {c["field"]: c["new"] for c in approved["changes"]}["status"] == "approved"
    assert disbursed["event_type"] == "payroll_run.disbursed"
    assert {c["field"]: c["new"] for c in disbursed["changes"]}["total_workers"] == 1


@pytest.mark.asyncio
async def test_nothing_is_recorded_for_a_change_rolled_back(db_session, recorded):
    events, _ = recorded
    stage(db_session, TEST_ORG_ID, category="payroll", event_type="x", action="x", subject_type="t")
    await db_session.rollback()
    await db_session.commit()
    await audit_client.drain()
    assert events == []


@pytest.mark.asyncio
async def test_nothing_is_recorded_for_a_session_closed_without_commit(db_session, recorded):
    events, _ = recorded
    stage(db_session, TEST_ORG_ID, category="payroll", event_type="x", action="x", subject_type="t")
    await db_session.close()
    await db_session.commit()
    await audit_client.drain()
    assert events == []


@pytest.mark.asyncio
async def test_a_savepoint_released_waits_for_the_outer_commit(db_session, recorded):
    events, _ = recorded
    await db_session.connection()  # the outer transaction
    async with db_session.begin_nested():
        stage(db_session, TEST_ORG_ID, category="payroll", event_type="x", action="x", subject_type="t")
    await audit_client.drain()
    assert events == []  # released, not yet saved
    await db_session.rollback()
    await db_session.commit()
    await audit_client.drain()
    assert events == []


@pytest.mark.asyncio
async def test_a_staged_event_is_sent_once_on_commit(db_session, recorded):
    events, _ = recorded
    stage(db_session, TEST_ORG_ID, category="payroll", event_type="x", action="x", subject_type="t")
    await db_session.commit()
    await db_session.commit()
    await audit_client.drain()
    assert [e["event_type"] for e in events] == ["x"]


@pytest.mark.asyncio
async def test_insight_refusing_does_not_fail_the_action(async_client, recorded):
    events, answer = recorded
    answer["status"] = 500
    worker_id = await make_worker(async_client)
    res = await async_client.post(f"/v1/workers/{worker_id}/bank-accounts", json=BANK)
    await audit_client.drain()
    assert res.status_code == 201 and len(events) == 1


@pytest.mark.asyncio
async def test_staged_events_are_dropped_when_not_started(db_session):
    stage(db_session, TEST_ORG_ID, category="payroll", event_type="x", action="x", subject_type="t", subject_id=uuid.uuid4())
    await db_session.commit()
    assert not audit_client._tasks
    assert "audit_events" not in db_session.sync_session.info
