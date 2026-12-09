import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
import pytest
from httpx import AsyncClient

from models.attendance import WorkShift
from services.attendance_service import calculate_overtime


def test_overtime_enterprise_gates():
    shift = WorkShift(
        name="General 9-6",
        start_time=time(9, 0),
        end_time=time(18, 0),
        min_overtime_threshold_minutes=30,
        overtime_rounding_interval_minutes=15,
        is_overtime_eligible=True,
    )

    # 1. 25 minutes after shift: Under 30-minute qualification gate -> 0 hours
    t25 = datetime(2026, 3, 10, 18, 25, tzinfo=timezone.utc)
    raw, hrs = calculate_overtime(shift, t25)
    assert raw == 25
    assert hrs == Decimal("0.0")

    # 2. 35 minutes after shift: Passes 30m gate, rounds to 30m (2 quarter-hours) -> 0.5 hours
    t35 = datetime(2026, 3, 10, 18, 35, tzinfo=timezone.utc)
    raw, hrs = calculate_overtime(shift, t35)
    assert raw == 35
    assert hrs == Decimal("0.5")

    # 3. 42 minutes after shift: Rounds to 45m (3 quarter-hours) -> 0.75 hours
    t42 = datetime(2026, 3, 10, 18, 42, tzinfo=timezone.utc)
    raw, hrs = calculate_overtime(shift, t42)
    assert raw == 42
    assert hrs == Decimal("0.75")

    # 4. 60 minutes after shift: Exactly 1 hour
    t60 = datetime(2026, 3, 10, 19, 0, tzinfo=timezone.utc)
    raw, hrs = calculate_overtime(shift, t60)
    assert raw == 60
    assert hrs == Decimal("1.0")


@pytest.mark.asyncio
async def test_attendance_and_backdated_records(async_client: AsyncClient):
    client = async_client

    # 1. Create a worker
    worker_res = await client.post(
        "/v1/workers",
        json={
            "first_name": "Vikram",
            "last_name": "Patel",
            "work_email": "vikram.patel@company.com",
            "designation": "Systems Architect",
            "employment_type": "full_time",
            "date_of_joining": "2020-01-15",  # Back-dated historical employee
        },
    )
    assert worker_res.status_code == 201
    worker_id = worker_res.json()["id"]

    # 2. Create a shift
    shift_res = await client.post(
        "/api/people/v1/shifts",
        json={
            "name": "Standard Core Shift",
            "start_time": "09:00:00",
            "end_time": "18:00:00",
            "grace_period_minutes": 15,
            "min_overtime_threshold_minutes": 30,
            "overtime_rounding_interval_minutes": 15,
            "is_default": True,
        },
    )
    assert shift_res.status_code == 201
    shift_id = shift_res.json()["id"]

    # 3. Insert historical back-dated attendance from 2021
    past_res = await client.post(
        "/api/people/v1/attendance/record",
        json={
            "worker_id": worker_id,
            "work_date": "2021-08-16",  # Historical back-date
            "clock_in_time": "2021-08-16T09:02:00Z",
            "clock_out_time": "2021-08-16T18:05:00Z",
            "shift_id": shift_id,
            "status": "present",
            "notes": "Historical import from legacy biometric system",
        },
    )
    assert past_res.status_code == 201
    att = past_res.json()
    assert att["work_date"] == "2021-08-16"
    assert att["status"] == "present"
    assert att["working_minutes"] == 543

    # 4. Clock in today with late detection
    cin_res = await client.post(
        "/api/people/v1/attendance/clock-in",
        json={
            "worker_id": worker_id,
            "clock_in_time": "2026-03-10T09:25:00+05:30",  # 25m after 9am IST (> 15m grace)
        },
    )
    assert cin_res.status_code == 200
    cin_data = cin_res.json()
    assert cin_data["is_late"] is True
    assert cin_data["late_minutes"] == 25

    # 5. Clock out with overtime trigger (18:45 -> 45m OT)
    cout_res = await client.post(
        "/api/people/v1/attendance/clock-out",
        json={
            "worker_id": worker_id,
            "clock_out_time": "2026-03-10T18:45:00+05:30",
        },
    )
    assert cout_res.status_code == 200

    # 6. Verify attendance list includes both today and historical 2021 record
    att_list = await client.get(f"/api/people/v1/attendance?worker_id={worker_id}")
    assert att_list.status_code == 200
    records = att_list.json()
    assert len(records) >= 2
    dates = [r["work_date"] for r in records]
    assert "2021-08-16" in dates
    assert "2026-03-10" in dates


@pytest.mark.asyncio
async def test_lateness_and_the_day_are_the_organizations_local_ones(async_client, identity):
    """R9: an IST check-in compared with the shift's local start, filed under the IST date, returned with a zone."""
    from tests.conftest import TEST_ORG_ID

    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    worker = await async_client.post(
        "/v1/workers",
        json={"first_name": "Zone", "last_name": "Test", "work_email": "zone.test@company.com",
              "designation": "Engineer", "date_of_joining": "2025-01-01"},
    )
    worker_id = worker.json()["id"]
    shift = await async_client.post("/api/people/v1/shifts", json={
        "name": "General", "start_time": "09:00:00", "end_time": "18:00:00", "is_default": True,
    })
    assert shift.status_code == 201, shift.text

    # 03:55 UTC is 09:25 in India: 25 minutes late (the old code compared 03:55 with 09:00: on time).
    late = await async_client.post("/api/people/v1/attendance/clock-in", json={"worker_id": worker_id, "clock_in_time": "2026-03-10T03:55:00Z"})
    assert late.status_code == 200, late.text
    assert (late.json()["is_late"], late.json()["late_minutes"], late.json()["work_date"]) == (True, 25, "2026-03-10")
    assert late.json()["clock_in_time"] in ("2026-03-10T03:55:00Z", "2026-03-10T03:55:00+00:00")

    # 23:30 UTC on the 11th is 05:00 on the 12th in India: filed under the 12th (the old code: the 11th).
    early = await async_client.post("/api/people/v1/attendance/clock-in", json={"worker_id": worker_id, "clock_in_time": "2026-03-11T23:30:00Z"})
    assert early.json()["work_date"] == "2026-03-12"
    assert early.json()["is_late"] is False

    # Without a zone, a time typed by a manager is India time.
    typed = await async_client.post("/api/people/v1/attendance/clock-in", json={"worker_id": worker_id, "clock_in_time": "2026-03-13T09:05:00"})
    assert (typed.json()["work_date"], typed.json()["is_late"]) == ("2026-03-13", False)
    assert typed.json()["clock_in_time"] in ("2026-03-13T03:35:00Z", "2026-03-13T03:35:00+00:00")

    # Overtime against the local shift end: 13:30 UTC is 19:00 IST, an hour after 18:00.
    out = await async_client.post("/api/people/v1/attendance/clock-out", json={"worker_id": worker_id, "clock_out_time": "2026-03-13T13:30:00Z"})
    assert out.status_code == 200, out.text
    assert out.json()["working_minutes"] == 595
    claims = (await async_client.get("/v1/overtime/claims", params={"status": "pending"})).json()
    assert [float(c["rounded_overtime_hours"]) for c in claims if c["worker_id"] == worker_id] == [1.0]


@pytest.mark.asyncio
async def test_typed_times_on_records_and_corrections_are_local(async_client, identity):
    """R9: a back-dated record and a correction typed without a zone are India time, kept in UTC."""
    from tests.conftest import TEST_ORG_ID

    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    worker = await async_client.post(
        "/v1/workers",
        json={"first_name": "Typed", "work_email": "typed.time@company.com", "designation": "Engineer", "date_of_joining": "2025-01-01"},
    )
    worker_id = worker.json()["id"]
    record = await async_client.post("/api/people/v1/attendance/record", json={
        "worker_id": worker_id, "work_date": "2026-02-02",
        "clock_in_time": "2026-02-02T09:00:00", "clock_out_time": "2026-02-02T18:00:00",
    })
    assert record.status_code in (200, 201), record.text
    assert record.json()["clock_in_time"] in ("2026-02-02T03:30:00Z", "2026-02-02T03:30:00+00:00")
    assert record.json()["working_minutes"] == 540

    correction = await async_client.post("/v1/attendance/regularizations", json={
        "worker_id": worker_id, "work_date": "2026-02-03", "requested_clock_in": "2026-02-03T09:30:00",
        "requested_clock_out": "2026-02-03T18:00:00", "reason": "Badge reader down",
    })
    assert correction.status_code == 201, correction.text
    assert correction.json()["requested_clock_in"] in ("2026-02-03T04:00:00Z", "2026-02-03T04:00:00+00:00")
