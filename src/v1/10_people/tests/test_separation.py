import uuid
from datetime import date
from decimal import Decimal
import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_full_separation_clearance_and_settlement(async_client: AsyncClient):
    client = async_client

    # 1. Create a Position
    pos_res = await client.post(
        "/api/people/v1/positions",
        json={
            "title": "Lead Security Architect - Seat 1",
            "effective_from": "2020-01-01",
        },
    )
    assert pos_res.status_code == 201
    pos_id = pos_res.json()["id"]

    # 2. Create worker
    worker_res = await client.post(
        "/v1/workers",
        json={
            "first_name": "Kavita",
            "last_name": "Rao",
            "work_email": "kavita.rao@company.com",
            "designation": "Lead Security Architect",
            "employment_type": "full_time",
            "date_of_joining": "2020-05-01",
        },
    )
    assert worker_res.status_code == 201
    worker_id = worker_res.json()["id"]

    # 3. Create salary structure
    sal_res = await client.post(
        "/api/people/v1/salary-structures",
        json={
            "worker_id": worker_id,
            "currency": "USD",
            "basic_salary": 9000.0,
            "gross_monthly": 12000.0,
            "annual_ctc": 144000.0,
            "effective_from": "2020-05-01",
            "is_current": True,
        },
    )
    assert sal_res.status_code == 201

    # 4. Create encashable leave plan and credit 10 days
    plan_res = await client.post(
        "/api/people/v1/leave-plans",
        json={
            "code": "EARNED_LEAVE",
            "name": "Earned Leave",
            "annual_quota": 15.0,
            "is_encashable": True,
        },
    )
    assert plan_res.status_code == 201
    plan_id = plan_res.json()["id"]

    await client.post(
        "/api/people/v1/leaves/adjust-balance",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "transaction_type": "opening_balance",
            "units_days": 10.0,
            "effective_date": "2020-05-01",
            "description": "Opening leave credit",
        },
    )

    # 5. Initiate separation
    sep_res = await client.post(
        "/api/people/v1/separations",
        json={
            "worker_id": worker_id,
            "separation_type": "resignation",
            "resignation_date": "2026-03-01",
            "contractual_lwd": "2026-03-31",
            "agreed_lwd": "2026-03-31",
            "notice_shortfall_days": 0,
            "reason": "Relocating abroad",
        },
    )
    assert sep_res.status_code == 201
    sep = sep_res.json()
    sep_id = sep["id"]
    assert sep["separation_code"].startswith("SEP-")
    assert sep["status"] == "clearance_pending"
    assert len(sep["clearances"]) == 5

    # 6. Clear all 5 departments
    for dept in ["it_assets", "finance", "admin", "team_lead", "hr"]:
        cl_res = await client.patch(
            f"/api/people/v1/separations/{sep_id}/clearance",
            json={
                "department": dept,
                "status": "cleared",
                "remarks": f"No dues in {dept}",
            },
        )
        assert cl_res.status_code == 200

    # 7. Check that separation status transitioned to clearance_completed
    sep_check = await client.get(f"/api/people/v1/separations/{sep_id}")
    assert sep_check.status_code == 200
    assert sep_check.json()["status"] == "clearance_completed"

    # 8. Calculate Full and Final (F&F) settlement
    fnf_res = await client.post(f"/api/people/v1/separations/{sep_id}/settlement")
    assert fnf_res.status_code == 201
    fnf = fnf_res.json()
    # Basic = 9,000 / 30 = 300 per day. 10 encashable days = 3,000.
    assert float(fnf["encashable_leave_days"]) == 10.0
    assert float(fnf["encashable_leaves_amount"]) == 3000.0
    assert float(fnf["net_payable"]) == 3000.0

    # 9. Finalize exit
    final_res = await client.post(f"/api/people/v1/separations/{sep_id}/finalize")
    assert final_res.status_code == 200
    final_sep = final_res.json()
    assert final_sep["status"] == "exited"

    # 10. Verify worker is marked exited
    worker_check = await client.get(f"/v1/workers/{worker_id}")
    assert worker_check.status_code == 200
    assert worker_check.json()["status"] == "exited"
    assert worker_check.json()["last_working_date"] == "2026-03-31"

    # 11. The exit ends the person's posts
    posts = (await client.get(f"/v1/workers/{worker_id}/posts", params={"include_ended": True})).json()["data"]
    assert [(p["post_type"], p["status"], p["end_date"]) for p in posts] == [("primary", "ended", "2026-03-31")]


@pytest.mark.asyncio
async def test_settlement_without_a_salary_is_in_the_default_currency(async_client: AsyncClient):
    """No salary to take a currency from: the settlement is in the default (INR), never USD."""
    worker_res = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Ravi",
            "last_name": "Nair",
            "work_email": "ravi.nair@company.com",
            "designation": "Engineer",
            "employment_type": "full_time",
            "date_of_joining": "2024-01-01",
        },
    )
    assert worker_res.status_code == 201
    sep_res = await async_client.post(
        "/v1/separations",
        json={
            "worker_id": worker_res.json()["id"],
            "separation_type": "resignation",
            "resignation_date": "2026-03-01",
            "contractual_lwd": "2026-03-31",
            "agreed_lwd": "2026-03-31",
            "notice_shortfall_days": 0,
        },
    )
    assert sep_res.status_code == 201
    sep_id = sep_res.json()["id"]
    for dept in ["it_assets", "finance", "admin", "team_lead", "hr"]:
        res = await async_client.patch(f"/v1/separations/{sep_id}/clearance", json={"department": dept, "status": "cleared"})
        assert res.status_code == 200

    fnf_res = await async_client.post(f"/v1/separations/{sep_id}/settlement")
    assert fnf_res.status_code == 201
    assert fnf_res.json()["currency"] == "INR"


async def _exit_case(client: AsyncClient, email: str, *, with_salary: bool = True) -> tuple[str, str]:
    """An employee (with a salary and 10 encashable leave days) and an exit with every clearance done."""
    worker_res = await client.post(
        "/v1/workers",
        json={
            "first_name": "Govind",
            "last_name": "Test",
            "work_email": email,
            "designation": "Engineer",
            "employment_type": "full_time",
            "date_of_joining": "2024-01-01",
        },
    )
    assert worker_res.status_code == 201
    worker_id = worker_res.json()["id"]
    if with_salary:
        sal = await client.post(
            "/v1/salary-structures",
            json={"worker_id": worker_id, "currency": "INR", "basic_salary": 30000.0, "gross_monthly": 30000.0,
                  "annual_ctc": 360000.0, "effective_from": "2024-01-01"},
        )
        assert sal.status_code == 201, sal.text
    plan = await client.post("/v1/leave-plans", json={"code": f"EL-{email[:4]}", "name": "Earned", "annual_quota": 15.0, "is_encashable": True})
    await client.post(
        "/v1/leaves/adjust-balance",
        json={"worker_id": worker_id, "leave_plan_id": plan.json()["id"], "transaction_type": "opening_balance",
              "units_days": 10.0, "effective_date": "2024-01-01"},
    )
    sep_res = await client.post(
        "/v1/separations",
        json={"worker_id": worker_id, "resignation_date": "2026-11-11", "contractual_lwd": "2026-12-03",
              "agreed_lwd": "2026-12-27", "notice_shortfall_days": 0},
    )
    assert sep_res.status_code == 201
    sep_id = sep_res.json()["id"]
    for dept in ["it_assets", "finance", "admin", "team_lead", "hr"]:
        assert (await client.patch(f"/v1/separations/{sep_id}/clearance", json={"department": dept, "status": "cleared"})).status_code == 200
    return worker_id, sep_id


@pytest.mark.asyncio
async def test_open_exit_can_be_edited(async_client: AsyncClient):
    worker_id, sep_id = await _exit_case(async_client, "open.edit@company.com")

    res = await async_client.patch(f"/v1/separations/{sep_id}", json={"agreed_lwd": "2026-12-10", "reason": "Family reasons"})
    assert res.status_code == 200, res.text
    assert res.json()["agreed_lwd"] == "2026-12-10"
    assert res.json()["reason"] == "Family reasons"
    assert res.json()["status"] == "clearance_completed"  # the edit does not move the case on
    assert (await async_client.get(f"/v1/workers/{worker_id}")).json()["last_working_date"] == "2026-12-10"

    bad = await async_client.patch(f"/v1/separations/{sep_id}", json={"agreed_lwd": "2026-11-01"})
    assert bad.status_code == 422  # before the resignation date


@pytest.mark.asyncio
async def test_finalized_exit_moves_to_an_earlier_last_working_day(async_client: AsyncClient):
    """Someone left earlier than planned: the closed exit is corrected and everything it wrote follows."""
    worker_id, sep_id = await _exit_case(async_client, "left.early@company.com")
    assert (await async_client.post(f"/v1/separations/{sep_id}/settlement")).status_code == 201
    assert (await async_client.post(f"/v1/separations/{sep_id}/finalize")).status_code == 200

    res = await async_client.patch(f"/v1/separations/{sep_id}", json={"agreed_lwd": "2026-12-05", "notice_shortfall_days": 2})
    assert res.status_code == 200, res.text
    case = res.json()
    assert case["status"] == "exited"
    assert case["agreed_lwd"] == "2026-12-05"
    # 30,000 / 30 = 1,000 a day: 10 leave days paid (10,000) less 2 shortfall days (2,000).
    assert Decimal(str(case["settlement"]["notice_shortfall_deduction"])) == Decimal("2000.00")
    assert Decimal(str(case["settlement"]["net_payable"])) == Decimal("8000.00")
    assert case["settlement"]["currency"] == "INR"

    worker = (await async_client.get(f"/v1/workers/{worker_id}")).json()
    assert worker["status"] == "exited"
    assert worker["last_working_date"] == "2026-12-05"
    posts = (await async_client.get(f"/v1/workers/{worker_id}/posts", params={"include_ended": True})).json()["data"]
    assert [p["end_date"] for p in posts] == ["2026-12-05"]


@pytest.mark.asyncio
async def test_withdrawn_exit_cannot_be_edited(async_client: AsyncClient):
    _, sep_id = await _exit_case(async_client, "stays@company.com")
    assert (await async_client.post(f"/v1/separations/{sep_id}/withdrawal", json={})).status_code == 200
    res = await async_client.patch(f"/v1/separations/{sep_id}", json={"agreed_lwd": "2026-12-10"})
    assert res.status_code == 409
