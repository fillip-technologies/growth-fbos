"""Tests for AI-3: company calendar defaults and shift rules in attendance import."""

from datetime import date, datetime, time, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select

from dependencies import get_actor
from main import app
from models.attendance import DailyAttendance, WorkShift
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_attendance_defaults_endpoint_calendar_fallback_and_permissions(async_client: httpx.AsyncClient, identity):
    # Without a company calendar -> defaults to Sunday ([6])
    no_cal = await async_client.get("/v1/worker-imports/attendance/defaults", params={"month": 11, "year": 2026})
    assert no_cal.status_code == 200, no_cal.text
    assert no_cal.json() == {
        "month": 11,
        "year": 2026,
        "weekly_off_days": [6],
        "holidays": [],
        "calendar_found": False,
    }

    # With a company calendar: Mon-Fri working, Sat & Sun no hours, holidays in Nov + Dec + extra working day overriding one
    cal_id = str(uuid.uuid4())
    identity.calendars[TEST_ORG_ID] = {
        "company_calendar_id": cal_id,
        "unit_calendars": {},
        "calendars": [
            {
                "id": cal_id,
                "timezone": "Asia/Kolkata",
                "weekly_hours": {
                    "mon": [["09:30", "18:30"]],
                    "tue": [["09:30", "18:30"]],
                    "wed": [["09:30", "18:30"]],
                    "thu": [["09:30", "18:30"]],
                    "fri": [["09:30", "18:30"]],
                    "sat": [],
                },
                "holidays": [
                    {"date": "2026-11-11", "is_half_day": False},
                    {"date": "2026-11-19", "is_half_day": True},
                    {"date": "2026-11-14", "is_half_day": False},  # overridden by extra working day
                    {"date": "2026-12-25", "is_half_day": False},
                ],
                "working_days": [{"date": "2026-11-14", "hours": [["10:00", "14:00"]]}],
            }
        ],
    }

    with_cal = await async_client.get("/v1/worker-imports/attendance/defaults", params={"month": 11, "year": 2026})
    assert with_cal.status_code == 200
    assert with_cal.json() == {
        "month": 11,
        "year": 2026,
        "weekly_off_days": [5, 6],
        "holidays": [
            {"date": "2026-11-11", "is_half_day": False},
            {"date": "2026-11-19", "is_half_day": True},
        ],
        "calendar_found": True,
    }

    # Different organization doesn't see TEST_ORG_ID's calendar (tenant isolation)
    org2 = uuid.UUID("0191f3a2-0011-7011-8077-000000888888")
    other_org = await async_client.get(
        "/v1/worker-imports/attendance/defaults",
        params={"month": 11, "year": 2026},
        headers={"X-Organization-Id": str(org2)},
    )
    assert other_org.status_code == 200
    assert other_org.json()["calendar_found"] is False

    # Identity outage degrades safely to Sunday fallback
    identity.down = True
    outage = await async_client.get("/v1/worker-imports/attendance/defaults", params={"month": 11, "year": 2026})
    assert outage.status_code == 200
    assert outage.json()["weekly_off_days"] == [6]
    identity.down = False

    # Permissions check
    saved = app.dependency_overrides[get_actor]
    try:
        async def no_att_perm() -> Actor:
            return Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="No Att",
                is_superuser=False,
                permissions=frozenset([permissions.WORKER_IMPORT]),
            )

        app.dependency_overrides[get_actor] = no_att_perm
        assert (await async_client.get("/v1/worker-imports/attendance/defaults", params={"month": 11, "year": 2026})).status_code == 403
    finally:
        app.dependency_overrides[get_actor] = saved


async def test_attendance_import_applies_calendar_holidays_and_shift_rules(
    async_client: httpx.AsyncClient, db_session, identity
):
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    cal_id = str(uuid.uuid4())
    identity.calendars[TEST_ORG_ID] = {
        "company_calendar_id": cal_id,
        "unit_calendars": {},
        "calendars": [
            {
                "id": cal_id,
                "timezone": "Asia/Kolkata",
                "weekly_hours": {
                    "mon": [["09:30", "18:30"]],
                    "tue": [["09:30", "18:30"]],
                    "wed": [["09:30", "18:30"]],
                    "thu": [["09:30", "18:30"]],
                    "fri": [["09:30", "18:30"]],
                },
                "holidays": [
                    {"date": "2026-11-11", "is_half_day": False},
                    {"date": "2026-11-12", "is_half_day": False},
                ],
                "working_days": [],
            }
        ],
    }

    default_shift = WorkShift(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Day Shift",
        start_time=time(9, 30),
        end_time=time(18, 30),
        grace_period_minutes=15,
        half_day_hours=4.0,
        full_day_hours=8.0,
        is_default=True,
    )
    late_shift = WorkShift(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Morning 11",
        start_time=time(11, 0),
        end_time=time(20, 0),
        grace_period_minutes=10,
        half_day_hours=4.0,
        full_day_hours=8.0,
        is_default=False,
    )
    db_session.add_all([default_shift, late_shift])

    w_def = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-D1",
                "attendance_code": "101",
                "first_name": "Meera",
                "last_name": "Nair",
                "work_email": "meera.ai3@co.com",
                "designation": "Analyst",
                "date_of_joining": "2026-01-01",
            },
        )
    ).json()
    w_custom = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-C1",
                "attendance_code": "102",
                "first_name": "Kabir",
                "last_name": "Roy",
                "work_email": "kabir.ai3@co.com",
                "designation": "Support",
                "date_of_joining": "2026-01-01",
            },
        )
    ).json()

    # Link Kabir's prior attendance to late_shift (11:00 start)
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(w_custom["id"]),
            work_date=date(2026, 10, 31),
            shift_id=late_shift.id,
            status="present",
            source="app",
        )
    )
    default_shift_id = default_shift.id
    late_shift_id = late_shift.id
    await db_session.commit()

    # Days of Nov 2026:
    # 7 (Sat): A -> weekly_off from calendar (omitted weekly_off_days)
    # 9 (Mon): Meera 09:44-18:00 (grace ok, 496m >= 480m -> present, not late)
    #          Kabir 10:55-19:30 (on time for 11:00 shift -> present, not late)
    # 10 (Tue): Meera 09:46-18:30 (16m > 15m grace -> present, is_late=True, late_minutes=16)
    #           Kabir 11:15-19:30 (15m > 10m grace -> present, is_late=True, late_minutes=15)
    # 11 (Wed, holiday): Meera A -> holiday; Kabir 10:00-14:00 -> punched on holiday -> present
    # 12 (Thu, holiday): Meera A -> holiday
    # 13 (Fri): Meera 09:30-14:30 (300m < 480m and >= 240m -> half_day, no below-half warning)
    # 16 (Mon): Meera 09:30-12:00 (150m < 240m -> STILL half_day + warning, NEVER absent)
    grid = [
        ["Monthly Attendance Report\nFor the Month of : November-2026"],
        ["Emp Code", "Emp Name", "7", "9", "10", "11", "12", "13", "16"],
        ["101", "Meera Nair", "A", "09:44\n18:00", "09:46\n18:30", "A", "A", "09:30\n14:30", "09:30\n12:00"],
        ["102", "Kabir Roy", "A", "10:55\n19:30", "11:15\n19:30", "10:00\n14:00", "A", "11:00\n19:30", "11:00\n19:30"],
    ]

    check = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={"file_name": "nov_shift.xls", "replace_imported": False, "grid": grid},
    )
    assert check.status_code == 200, check.text
    c_data = check.json()
    assert c_data["weekly_off_days"] == [5, 6]
    assert c_data["holidays"] == ["2026-11-11", "2026-11-12"]

    meera_days = {d["day"]: d for d in c_data["employees"][0]["days"]}
    kabir_days = {d["day"]: d for d in c_data["employees"][1]["days"]}

    assert meera_days[7]["status"] == "weekly_off"
    assert meera_days[9]["status"] == "present" and meera_days[9]["is_late"] is False
    assert meera_days[10]["status"] == "present" and meera_days[10]["is_late"] is True and meera_days[10]["late_minutes"] == 16
    assert meera_days[11]["status"] == "holiday"
    assert meera_days[12]["status"] == "holiday"
    assert meera_days[13]["status"] == "half_day" and meera_days[13]["warnings"] == []
    assert meera_days[16]["status"] == "half_day"
    assert any("below half-day" in w.lower() for w in meera_days[16]["warnings"])

    assert kabir_days[9]["is_late"] is False
    assert kabir_days[10]["is_late"] is True and kabir_days[10]["late_minutes"] == 15
    assert kabir_days[11]["status"] == "present"
    assert any("holiday" in w.lower() for w in kabir_days[11]["warnings"])

    run = await async_client.post(f"/v1/worker-imports/{c_data['worker_import']['id']}/run", json={})
    assert run.status_code == 200

    db_session.expire_all()
    m_rows = {
        r.work_date.day: r
        for r in (
            await db_session.execute(
                select(DailyAttendance).where(DailyAttendance.worker_id == uuid.UUID(w_def["id"]))
            )
        ).scalars()
    }
    assert m_rows[10].is_late is True and m_rows[10].late_minutes == 16 and m_rows[10].shift_id == default_shift_id
    assert m_rows[11].status == "holiday" and m_rows[11].shift_id is None
    assert m_rows[16].status == "half_day" and m_rows[16].working_minutes == 150

    k_rows = {
        r.work_date.day: r
        for r in (
            await db_session.execute(
                select(DailyAttendance).where(DailyAttendance.worker_id == uuid.UUID(w_custom["id"]))
            )
        ).scalars()
    }
    assert k_rows[10].shift_id == late_shift_id and k_rows[10].late_minutes == 15
