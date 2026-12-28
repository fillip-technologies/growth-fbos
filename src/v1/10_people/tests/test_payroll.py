import uuid
from datetime import date
from decimal import Decimal
import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_payroll_run_and_reimbursement_settlement(async_client: AsyncClient, db_session):
    from services.payroll_service import approve_payroll_run
    from tests.conftest import TEST_ORG_ID, TEST_USER_ID

    client = async_client

    # 1. Create worker
    worker_res = await client.post(
        "/v1/workers",
        json={
            "first_name": "Siddharth",
            "last_name": "Verma",
            "work_email": "sid.verma@company.com",
            "designation": "Engineering Manager",
            "employment_type": "full_time",
            "date_of_joining": "2021-02-01",
        },
    )
    assert worker_res.status_code == 201
    worker_id = worker_res.json()["id"]

    # 2. Assign salary structure with historical back-dating
    sal_res = await client.post(
        "/api/people/v1/salary-structures",
        json={
            "worker_id": worker_id,
            "currency": "USD",
            "basic_salary": 10000.0,
            "hra": 3000.0,
            "special_allowance": 2000.0,
            "pf_deduction": 1200.0,
            "pt_deduction": 0.0,
            "tds_tax": 800.0,
            "gross_monthly": 15000.0,
            "annual_ctc": 180000.0,
            "effective_from": "2021-02-01",  # Historical joining salary
            "is_current": True,
        },
    )
    assert sal_res.status_code == 201
    assert sal_res.json()["effective_from"] == "2021-02-01"

    # 3. Submit an expense reimbursement
    claim_res = await client.post(
        "/api/people/v1/reimbursements",
        json={
            "worker_id": worker_id,
            "category": "broadband",
            "amount": 150.0,
            "currency": "USD",
            "spent_date": "2026-03-05",
            "description": "High-speed internet for remote development setup",
        },
    )
    assert claim_res.status_code == 201
    claim = claim_res.json()
    assert claim["claim_code"].startswith("EXP-")
    claim_id = claim["id"]

    # 4. Approve reimbursement
    appr_res = await client.patch(f"/api/people/v1/reimbursements/{claim_id}/approve?approved=true")
    assert appr_res.status_code == 200
    assert appr_res.json()["status"] == "approved"

    # 5. Run monthly payroll for 2026-03
    pay_res = await client.post(
        "/api/people/v1/payroll/runs",
        json={
            "year": 2026,
            "month": 3,
        },
    )
    assert pay_res.status_code == 201
    payroll = pay_res.json()
    assert payroll["payroll_code"].startswith("PAY-2026-03-")
    assert payroll["status"] == "calculated"
    assert payroll["total_workers"] >= 1
    run_id = payroll["id"]

    # 6. Fetch detailed payroll run and verify payslip math
    detail_res = await client.get(f"/api/people/v1/payroll/runs/{run_id}")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    matched_slips = [s for s in detail["payslips"] if s["worker_id"] == worker_id]
    assert len(matched_slips) == 1
    slip = matched_slips[0]

    # Math verification:
    # basic: 10,000, allowances: 5,000, reimbursements: 150
    # gross_earned: 15,150
    # deductions: 1,200 + 800 = 2,000
    # net_payable: 13,150
    assert float(slip["basic_earned"]) == 10000.0
    assert float(slip["allowances_earned"]) == 5000.0
    assert float(slip["reimbursements_pay"]) == 150.0
    assert float(slip["gross_earned"]) == 15150.0
    assert float(slip["total_deductions"]) == 2000.0
    assert float(slip["net_payable"]) == 13150.0

    # 7. Approve and disburse payroll run
    await approve_payroll_run(db_session, TEST_ORG_ID, uuid.UUID(run_id), TEST_USER_ID)
    await db_session.commit()
    disburse_res = await client.post(f"/api/people/v1/payroll/runs/{run_id}/disburse")
    assert disburse_res.status_code == 200
    assert disburse_res.json()["status"] == "disbursed"


@pytest.mark.asyncio
async def test_an_employee_reads_only_their_own_pay_without_the_pay_permission(async_client: AsyncClient, db_session):
    """people.compensation.read is sensitive: without it, an employee still sees their own paid payslips and salary, and files claims."""
    from dependencies import get_actor
    from main import app
    from services.identity_client import Actor
    from services.payroll_service import approve_payroll_run
    from tests.conftest import TEST_ORG_ID, TEST_USER_ID

    employee_user_id = uuid.uuid4()
    worker = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Own", "last_name": "Pay", "work_email": "own.pay@company.com", "user_id": str(employee_user_id),
            "designation": "Engineer", "date_of_joining": "2025-01-01",
        },
    )
    assert worker.status_code == 201, worker.text
    worker_id = worker.json()["id"]
    other = await async_client.post(
        "/v1/workers",
        json={"first_name": "Some", "last_name": "One", "work_email": "some.one@company.com", "designation": "Engineer", "date_of_joining": "2025-01-01"},
    )
    salary = {
        "currency": "INR", "basic_salary": 50000.0, "hra": 20000.0, "special_allowance": 10000.0,
        "pf_deduction": 1800.0, "pt_deduction": 200.0, "tds_tax": 5000.0, "gross_monthly": 80000.0,
        "annual_ctc": 960000.0, "effective_from": "2025-01-01", "is_current": True,
    }
    for wid in (worker_id, other.json()["id"]):
        assert (await async_client.post("/api/people/v1/salary-structures", json={"worker_id": wid, **salary})).status_code == 201
    run = (await async_client.post("/api/people/v1/payroll/runs", json={"year": 2026, "month": 3})).json()

    def as_employee():
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=employee_user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Own", permissions=frozenset(),
        )

    admin = app.dependency_overrides[get_actor]
    as_employee()
    # A run not yet paid out stays hidden.
    assert (await async_client.get("/v1/workers/me/payslips")).json() == []

    app.dependency_overrides[get_actor] = admin
    await approve_payroll_run(db_session, TEST_ORG_ID, uuid.UUID(run["id"]), TEST_USER_ID)
    await db_session.commit()
    assert (await async_client.post(f"/api/people/v1/payroll/runs/{run['id']}/disburse")).status_code == 200

    as_employee()
    slips = (await async_client.get("/v1/workers/me/payslips")).json()
    assert [s["worker_id"] for s in slips] == [worker_id]
    assert slips[0]["status"] == "paid"
    mine = await async_client.get("/v1/workers/me/salary-structure")
    assert mine.status_code == 200 and mine.json()["worker_id"] == worker_id

    # Everyone else's pay still needs the permission.
    assert (await async_client.get("/api/people/v1/payroll/runs")).status_code == 403
    assert (await async_client.get(f"/api/people/v1/payroll/runs/{run['id']}")).status_code == 403
    assert (await async_client.get(f"/api/people/v1/salary-structures/{other.json()['id']}")).status_code == 403

    # Filing and listing one's own claims needs no pay permission; filing for someone else does.
    claim = {"category": "travel", "amount": 400.0, "currency": "INR", "spent_date": "2026-03-05", "description": "Cab"}
    filed = await async_client.post("/api/people/v1/reimbursements", json={"worker_id": worker_id, **claim})
    assert filed.status_code == 201, filed.text
    assert (await async_client.post("/api/people/v1/reimbursements", json={"worker_id": other.json()["id"], **claim})).status_code == 404
    assert [c["worker_id"] for c in (await async_client.get("/api/people/v1/reimbursements")).json()] == [worker_id]


@pytest.mark.asyncio
async def test_me_pay_routes_need_an_employee_record(async_client: AsyncClient):
    assert (await async_client.get("/v1/workers/me/payslips")).status_code == 404
    assert (await async_client.get("/v1/workers/me/salary-structure")).status_code == 404
