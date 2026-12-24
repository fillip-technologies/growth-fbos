import uuid
from datetime import date
from decimal import Decimal
import pytest
from tests.conftest import AS_APPROVER
from tests.conftest import TEST_ORG_ID
from httpx import AsyncClient
from sqlalchemy import select

from dependencies import get_actor
from main import app
from models.absence import LeaveAccrualLedger
from permissions import LEAVE_APPLY
from services.identity_client import Actor


@pytest.mark.asyncio
async def test_double_entry_leave_ledger_and_approvals(async_client: AsyncClient):
    client = async_client

    # 1. Create worker
    worker_res = await client.post(
        "/v1/workers",
        json={
            "first_name": "Meera",
            "last_name": "Nair",
            "work_email": "meera.nair@company.com",
            "designation": "Principal QA Engineer",
            "employment_type": "full_time",
            "date_of_joining": "2021-06-01",
        },
    )
    assert worker_res.status_code == 201
    worker_id = worker_res.json()["id"]

    # 2. Create Leave Plan
    plan_res = await client.post(
        "/api/people/v1/leave-plans",
        json={
            "code": "ANNUAL",
            "name": "Annual Paid Time Off",
            "annual_quota": 18.0,
            "carryforward_max": 5.0,
            "is_encashable": True,
        },
    )
    assert plan_res.status_code == 201
    plan_id = plan_res.json()["id"]

    # 3. Post historical opening balance (18 days credited in past)
    open_bal_res = await client.post(
        "/api/people/v1/leaves/adjust-balance",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "transaction_type": "opening_balance",
            "units_days": 18.0,
            "effective_date": "2021-06-01",  # Historical back-dated credit
            "description": "Opening leave quota for 2021 joining",
        },
    )
    assert open_bal_res.status_code == 201
    entry = open_bal_res.json()
    assert float(entry["balance_after"]) == 18.0
    assert entry["effective_date"] == "2021-06-01"

    # 4. Check worker balance summary
    bal_res = await client.get(f"/api/people/v1/leaves/balances/{worker_id}")
    assert bal_res.status_code == 200
    bals = bal_res.json()
    assert len(bals) == 1
    assert float(bals[0]["current_balance"]) == 18.0

    # 5. Submit leave request exceeding balance -> should fail 422
    fail_res = await client.post(
        "/api/people/v1/leaves/requests",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "days_count": 22.0,  # Exceeds 18 days!
            "reason": "Sabbatical",
        },
    )
    assert fail_res.status_code == 422

    # 6. Submit valid 3 days leave request
    req_res = await client.post(
        "/api/people/v1/leaves/requests",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "start_date": "2026-04-06",
            "end_date": "2026-04-08",
            "days_count": 3.0,
            "reason": "Family vacation",
        },
    )
    assert req_res.status_code == 201
    req_id = req_res.json()["id"]

    # 7. Approve leave request
    appr_res = await client.patch(f"/api/people/v1/leaves/requests/{req_id}/approve?approved=true", headers=AS_APPROVER)
    assert appr_res.status_code == 200
    assert appr_res.json()["status"] == "approved"

    # 8. Check worker balance after approval: 18 - 3 = 15.0
    bal_res2 = await client.get(f"/api/people/v1/leaves/balances/{worker_id}")
    assert bal_res2.status_code == 200
    bals2 = bal_res2.json()
    assert float(bals2[0]["current_balance"]) == 15.0


@pytest.mark.asyncio
async def test_internal_absences_lists_only_approved_leave_of_linked_workers(async_client):
    client = async_client
    org = str(TEST_ORG_ID)
    linked_user = str(uuid.uuid4())
    plan = (await client.post("/api/people/v1/leave-plans", json={"code": "ANNUAL", "name": "Annual", "annual_quota": 18.0})).json()["id"]

    async def request_leave(email: str, user_id, start: str, end: str, days: float, approve: bool) -> None:
        extra = {"user_id": user_id} if user_id else {}
        worker = (await client.post("/api/people/v1/workers", json={
            "first_name": "A", "last_name": "B", "work_email": email, "designation": "Engineer",
            "date_of_joining": "2021-06-01", **extra,
        })).json()["id"]
        await client.post("/api/people/v1/leaves/adjust-balance", json={
            "worker_id": worker, "leave_plan_id": plan, "transaction_type": "opening_balance",
            "units_days": 18.0, "effective_date": "2021-06-01"})
        req = (await client.post("/api/people/v1/leaves/requests", json={
            "worker_id": worker, "leave_plan_id": plan, "start_date": start, "end_date": end,
            "days_count": days, "reason": "x"})).json()["id"]
        if approve:
            await client.patch(f"/api/people/v1/leaves/requests/{req}/approve?approved=true", headers=AS_APPROVER)

    await request_leave("a@x.com", linked_user, "2026-04-06", "2026-04-08", 3.0, True)
    await request_leave("b@x.com", str(uuid.uuid4()), "2026-04-07", "2026-04-07", 0.5, True)
    await request_leave("c@x.com", str(uuid.uuid4()), "2026-04-07", "2026-04-07", 1.0, False)  # still pending
    await request_leave("d@x.com", None, "2026-04-07", "2026-04-07", 1.0, True)  # no login
    await request_leave("e@x.com", str(uuid.uuid4()), "2026-06-01", "2026-06-02", 2.0, True)  # outside window

    res = await client.get("/api/people/v1/internal/absences", params={"organization_id": org, "from": "2026-04-01", "to": "2026-04-30"})
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert len(rows) == 2
    assert {r["half_day"] for r in rows} == {False, True}
    assert linked_user in {r["user_id"] for r in rows}

    bad = await client.get("/api/people/v1/internal/absences", params={"organization_id": org, "from": "2026-04-30", "to": "2026-04-01"})
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_update_leave_plan_changes_only_sent_fields_and_validates(async_client: AsyncClient):
    created = await async_client.post(
        "/api/people/v1/leave-plans",
        json={
            "code": "ANNUAL",
            "name": "Annual Leave",
            "annual_quota": 18.0,
            "carryforward_max": 5.0,
            "accrual_frequency": "annual",
            "is_encashable": False,
        },
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]

    # Partial update touches only sent fields.
    partial = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        json={"name": "  Earned Leave  ", "annual_quota": 20.5},
    )
    assert partial.status_code == 200, partial.text
    body = partial.json()
    assert body["code"] == "ANNUAL"
    assert body["name"] == "Earned Leave"
    assert Decimal(str(body["annual_quota"])) == Decimal("20.50")
    assert Decimal(str(body["carryforward_max"])) == Decimal("5.00")
    assert body["accrual_frequency"] == "annual"
    assert body["is_encashable"] is False

    # Empty patch keeps everything as is.
    noop = await async_client.patch(f"/api/people/v1/leave-plans/{plan_id}", json={})
    assert noop.status_code == 200, noop.text
    assert noop.json()["name"] == "Earned Leave"

    # Full update persists on subsequent list read.
    updated = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        json={
            "name": "Paid Time Off",
            "annual_quota": 24,
            "carryforward_max": 10.25,
            "accrual_frequency": "monthly",
            "is_encashable": True,
        },
    )
    assert updated.status_code == 200, updated.text
    listed = (await async_client.get("/api/people/v1/leave-plans")).json()
    assert len(listed) == 1
    assert listed[0]["code"] == "ANNUAL"
    assert listed[0]["name"] == "Paid Time Off"
    assert Decimal(str(listed[0]["annual_quota"])) == Decimal("24.00")
    assert Decimal(str(listed[0]["carryforward_max"])) == Decimal("10.25")
    assert listed[0]["accrual_frequency"] == "monthly"
    assert listed[0]["is_encashable"] is True

    # Explicit null, out-of-range numbers, blank/long names, and invalid frequency are 422.
    invalid_payloads = [
        {"name": None},
        {"annual_quota": None},
        {"carryforward_max": None},
        {"accrual_frequency": None},
        {"is_encashable": None},
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 129},
        {"annual_quota": -0.5},
        {"annual_quota": 1000},
        {"annual_quota": 12.345},
        {"carryforward_max": -1},
        {"carryforward_max": 1000},
        {"accrual_frequency": "weekly"},
    ]
    for payload in invalid_payloads:
        res = await async_client.patch(f"/api/people/v1/leave-plans/{plan_id}", json=payload)
        assert res.status_code == 422, f"Expected 422 for {payload}, got {res.status_code}: {res.text}"

    # Boundary values 0 and 999.99 succeed.
    bounds = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        json={"annual_quota": 999.99, "carryforward_max": 0, "accrual_frequency": "quarterly"},
    )
    assert bounds.status_code == 200, bounds.text
    assert Decimal(str(bounds.json()["annual_quota"])) == Decimal("999.99")
    assert Decimal(str(bounds.json()["carryforward_max"])) == Decimal("0.00")
    assert bounds.json()["accrual_frequency"] == "quarterly"


@pytest.mark.asyncio
async def test_update_leave_plan_rejects_code_and_unknown_fields(async_client: AsyncClient):
    created = await async_client.post(
        "/api/people/v1/leave-plans",
        json={"code": "SICK", "name": "Sick Leave", "annual_quota": 10.0},
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]

    res_code = await async_client.patch(f"/api/people/v1/leave-plans/{plan_id}", json={"code": "NEW_SICK"})
    assert res_code.status_code == 422, res_code.text

    res_extra = await async_client.patch(f"/api/people/v1/leave-plans/{plan_id}", json={"unexpected": True})
    assert res_extra.status_code == 422, res_extra.text

    listed = (await async_client.get("/api/people/v1/leave-plans")).json()
    assert listed[0]["code"] == "SICK"


@pytest.mark.asyncio
async def test_update_leave_plan_refuses_other_organization(async_client: AsyncClient):
    created = await async_client.post(
        "/api/people/v1/leave-plans",
        json={"code": "CASUAL", "name": "Casual Leave", "annual_quota": 8.0},
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]

    other_org = str(uuid.uuid4())
    res = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        headers={"X-Organization-Id": other_org},
        json={"name": "Hijacked"},
    )
    assert res.status_code == 404, res.text

    listed = (await async_client.get("/api/people/v1/leave-plans")).json()
    assert listed[0]["name"] == "Casual Leave"


@pytest.mark.asyncio
async def test_update_leave_plan_requires_leave_approve_permission(async_client: AsyncClient):
    created = await async_client.post(
        "/api/people/v1/leave-plans",
        json={"code": "ANNUAL", "name": "Annual Leave", "annual_quota": 12.0},
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Employee",
        permissions=frozenset({LEAVE_APPLY}),
    )
    res = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        json={"name": "Self Edited"},
    )
    assert res.status_code == 403, res.text

    listed = (await async_client.get("/api/people/v1/leave-plans")).json()
    assert listed[0]["name"] == "Annual Leave"


@pytest.mark.asyncio
async def test_update_leave_plan_leaves_balances_and_ledger_unchanged(async_client: AsyncClient, db_session):
    worker = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Meera",
            "last_name": "Nair",
            "work_email": "meera.edit@company.com",
            "designation": "Engineer",
            "employment_type": "full_time",
            "date_of_joining": "2024-01-01",
        },
    )
    assert worker.status_code == 201, worker.text
    worker_id = worker.json()["id"]

    plan = await async_client.post(
        "/api/people/v1/leave-plans",
        json={"code": "ANNUAL", "name": "Annual Leave", "annual_quota": 18.0, "is_encashable": False},
    )
    assert plan.status_code == 201, plan.text
    plan_id = plan.json()["id"]

    credit = await async_client.post(
        "/api/people/v1/leaves/adjust-balance",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "transaction_type": "opening_balance",
            "units_days": 18.0,
            "effective_date": "2024-01-01",
            "description": "Opening balance",
        },
    )
    assert credit.status_code == 201, credit.text
    before_ledger = (
        await db_session.execute(
            select(LeaveAccrualLedger).where(LeaveAccrualLedger.leave_plan_id == uuid.UUID(plan_id))
        )
    ).scalars().all()
    assert len(before_ledger) == 1

    updated = await async_client.patch(
        f"/api/people/v1/leave-plans/{plan_id}",
        json={
            "name": "Annual Paid Leave",
            "annual_quota": 5.0,
            "carryforward_max": 2.0,
            "accrual_frequency": "monthly",
            "is_encashable": True,
        },
    )
    assert updated.status_code == 200, updated.text

    bals = (await async_client.get(f"/api/people/v1/leaves/balances/{worker_id}")).json()
    assert len(bals) == 1
    assert Decimal(str(bals[0]["current_balance"])) == Decimal("18.0")
    assert bals[0]["plan_name"] == "Annual Paid Leave"
    assert bals[0]["is_encashable"] is True

    after_ledger = (
        await db_session.execute(
            select(LeaveAccrualLedger).where(LeaveAccrualLedger.leave_plan_id == uuid.UUID(plan_id))
        )
    ).scalars().all()
    assert [row.id for row in after_ledger] == [row.id for row in before_ledger]
    assert Decimal(str(after_ledger[0].units_days)) == Decimal("18.00")
    assert Decimal(str(after_ledger[0].balance_after)) == Decimal("18.00")
