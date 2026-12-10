"""
Tests for AI-1:
- `workers.attendance_code`: optional create/update/clear, searchable, case-insensitive uniqueness per company,
  second-company isolation
- `daily_attendance.source`: "app" on clock-in, "manual" on POST /attendance/record and regularization
- `weekly_off` status accepted in POST /attendance/record, filtered in GET /attendance, ordered in summary,
  and does not deduct payroll salary (only `absent` deducts)
"""
from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest
from httpx import AsyncClient

from models.attendance import DailyAttendance
from models.worker import Worker
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_worker_attendance_code_crud_search_uniqueness_and_tenant_isolation(
    async_client: AsyncClient, db_session
):
    w1_res = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Asha",
            "last_name": "Rao",
            "work_email": "asha.att@co.com",
            "designation": "Engineer",
            "date_of_joining": "2025-01-01",
            "attendance_code": "M-12",
        },
    )
    assert w1_res.status_code == 201, w1_res.text
    w1 = w1_res.json()
    assert w1["attendance_code"] == "M-12"

    # Duplicate attendance_code (case-insensitive) within same company -> 409
    dup_create = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Bala",
            "last_name": "Nair",
            "work_email": "bala.att@co.com",
            "designation": "Engineer",
            "date_of_joining": "2025-01-01",
            "attendance_code": "m-12",
        },
    )
    assert dup_create.status_code == 409, dup_create.text

    w2_res = await async_client.post(
        "/v1/workers",
        json={
            "first_name": "Bala",
            "last_name": "Nair",
            "work_email": "bala.att@co.com",
            "designation": "Engineer",
            "date_of_joining": "2025-01-01",
        },
    )
    assert w2_res.status_code == 201, w2_res.text
    w2 = w2_res.json()
    assert w2["attendance_code"] is None

    # Update w2 to collide -> 409
    dup_patch = await async_client.patch(f"/v1/workers/{w2['id']}", json={"attendance_code": "M-12"})
    assert dup_patch.status_code == 409, dup_patch.text

    # Update w2 with free code, search by attendance_code, then clear with blank string
    ok_patch = await async_client.patch(f"/v1/workers/{w2['id']}", json={"attendance_code": "19"})
    assert ok_patch.status_code == 200, ok_patch.text
    assert ok_patch.json()["attendance_code"] == "19"

    searched = await async_client.get("/v1/workers", params={"search": "M-12"})
    assert searched.status_code == 200
    assert [r["id"] for r in searched.json()["data"]] == [w1["id"]]

    cleared = await async_client.patch(f"/v1/workers/{w2['id']}", json={"attendance_code": "  "})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["attendance_code"] is None

    # Second company can reuse "M-12" without conflict
    other_org = uuid.uuid4()
    from dependencies import get_actor
    from main import app

    other_actor = Actor(
        user_id=uuid.uuid4(),
        organization_id=other_org,
        user_type="employee",
        name="Other Admin",
        permissions=ALL_PEOPLE_PERMISSIONS,
    )
    prev_override = app.dependency_overrides.get(get_actor)
    app.dependency_overrides[get_actor] = lambda: other_actor
    try:
        other_w = await async_client.post(
            "/v1/workers",
            json={
                "first_name": "Other",
                "work_email": "other.att@other.com",
                "designation": "Engineer",
                "date_of_joining": "2025-01-01",
                "attendance_code": "M-12",
            },
        )
        assert other_w.status_code == 201, other_w.text
        assert other_w.json()["attendance_code"] == "M-12"
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_actor] = prev_override
        else:
            app.dependency_overrides.pop(get_actor, None)


async def test_attendance_source_weekly_off_summary_and_payroll(async_client: AsyncClient, db_session):
    w = (
        await async_client.post(
            "/v1/workers",
            json={
                "first_name": "Chitra",
                "work_email": "chitra.att@co.com",
                "designation": "Designer",
                "date_of_joining": "2026-01-01",
            },
        )
    ).json()
    wid = w["id"]

    # 1. Clock-in sets source='app'
    clocked = await async_client.post(
        "/v1/attendance/clock-in",
        json={"worker_id": wid, "clock_in_time": "2026-11-02T09:00:00Z"},
    )
    assert clocked.status_code == 200, clocked.text
    assert clocked.json()["source"] == "app"

    # 2. POST /attendance/record sets source='manual' and accepts status='weekly_off'
    wo_rec = await async_client.post(
        "/v1/attendance/record",
        json={"worker_id": wid, "work_date": "2026-11-07", "status": "weekly_off"},
    )
    assert wo_rec.status_code == 201, wo_rec.text
    assert wo_rec.json()["status"] == "weekly_off"
    assert wo_rec.json()["source"] == "manual"

    # 3. Unknown attendance status rejected with 422
    bad_status = await async_client.post(
        "/v1/attendance/record",
        json={"worker_id": wid, "work_date": "2026-11-08", "status": "bogus_status"},
    )
    assert bad_status.status_code == 422

    # 4. GET /attendance filters cleanly by weekly_off
    filtered = await async_client.get(
        "/v1/attendance",
        params={"worker_id": wid, "status": "weekly_off"},
    )
    assert filtered.status_code == 200
    assert [(r["work_date"], r["status"], r["source"]) for r in filtered.json()] == [
        ("2026-11-07", "weekly_off", "manual")
    ]

    # 5. Summary service includes weekly_off in today's summary
    today = date.today()
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(wid),
            work_date=today,
            status="weekly_off",
            source="import",
        )
    )
    await db_session.commit()

    summary = await async_client.get("/v1/workers/summary?months=1")
    assert summary.status_code == 200, summary.text
    buckets = {b["key"]: b["count"] for b in summary.json()["attendance_today"]["by_status"]}
    assert buckets.get("weekly_off") == 1

    # 6. Regularization on an absent day creates/updates DailyAttendance with source='manual'
    reg_res = await async_client.post(
        "/v1/attendance/regularizations",
        json={
            "worker_id": wid,
            "work_date": "2026-11-10",
            "requested_clock_in": "2026-11-10T09:00:00Z",
            "requested_clock_out": "2026-11-10T18:00:00Z",
            "reason": "Missed badge",
        },
    )
    assert reg_res.status_code == 201, reg_res.text
    dec_res = await async_client.patch(f"/v1/attendance/regularizations/{reg_res.json()['id']}/approve?approved=true")
    assert dec_res.status_code == 200, dec_res.text
    nov10 = await async_client.get(
        "/v1/attendance",
        params={"worker_id": wid, "start_date": "2026-11-10", "end_date": "2026-11-10"},
    )
    assert nov10.json()[0]["source"] == "manual"
    assert nov10.json()[0]["status"] == "regularized"

    # 7. Payroll deduction counts only 'absent', never 'weekly_off'
    sal = await async_client.post(
        "/v1/salary-structures",
        json={
            "worker_id": wid,
            "basic_salary": "30000.00",
            "hra": "0",
            "special_allowance": "0",
            "gross_monthly": "30000.00",
            "annual_ctc": "360000.00",
            "effective_from": "2026-01-01",
            "is_current": True,
        },
    )
    assert sal.status_code == 201, sal.text
    pay = await async_client.post("/v1/payroll/runs", json={"year": 2026, "month": 11})
    assert pay.status_code == 201, pay.text
    run_detail = (await async_client.get(f"/v1/payroll/runs/{pay.json()['id']}")).json()
    slip = [p for p in run_detail["payslips"] if p["worker_id"] == wid][0]
    assert Decimal(str(slip["unpaid_days"])) == Decimal("0")
    assert Decimal(str(slip["gross_earned"])) == Decimal("30000.00")
