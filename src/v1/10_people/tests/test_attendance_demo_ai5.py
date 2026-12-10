"""Tests for AI-5: end-to-end attendance import tests using anonymised NOV26 demo fixture."""

from copy import deepcopy
from datetime import date, datetime, time, timezone
import json
from pathlib import Path
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from dependencies import get_actor
from main import app
from models.absence import LeavePlan, LeaveRequest
from models.attendance import DailyAttendance, OvertimeRecord, WorkShift
from models.worker import Worker
import permissions
from services import notification_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "nov26_anonymized.json"


def _load_demo() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


async def _seed_12_demo_employees(
    async_client: httpx.AsyncClient, unit_main=None, unit_other=None, other_codes: set[str] | None = None
) -> dict[str, dict]:
    other_codes = other_codes or set()
    created: dict[str, dict] = {}
    for idx in range(1, 13):
        code = str(idx)
        uid = unit_other if code in other_codes else unit_main
        w = (
            await async_client.post(
                "/v1/workers",
                json={
                    "worker_code": f"EMP-2026-{idx:04d}",
                    "attendance_code": code,
                    "first_name": "Employee",
                    "last_name": code,
                    "work_email": f"emp{idx}.demo.ai5@co.com",
                    "designation": "Associate",
                    "date_of_joining": "2026-01-01",
                    "unit_id": str(uid) if uid else None,
                },
            )
        ).json()
        created[code] = w
    return created


async def test_nov26_demo_counts_weekly_off_saturday_and_rules(
    async_client: httpx.AsyncClient, db_session, identity, monkeypatch
):
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"

    workers = await _seed_12_demo_employees(async_client)
    demo = _load_demo()

    # 1. Sunday-only weekly off: 12 employees x 30 days = 360 total cells
    # Demo baseline counts: in+out = 141, single_time = 26 (present=167), A = 133, WO-I = 60
    sun_only = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": demo["file_name"],
            "weekly_off_days": [6],
            "replace_imported": False,
            "grid": demo["grid"],
        },
    )
    assert sun_only.status_code == 200, sun_only.text
    s_data = sun_only.json()
    assert s_data["month"] == 11 and s_data["year"] == 2026
    assert len(s_data["employees"]) == 12
    assert s_data["day_numbers"] == list(range(1, 31))
    assert s_data["totals"]["present"] == 141 + 26
    assert s_data["totals"]["missing_out_punch"] == 26
    assert s_data["totals"]["absent"] == 133
    assert s_data["totals"]["weekly_off"] == 60
    assert s_data["totals"]["present"] + s_data["totals"]["absent"] + s_data["totals"]["weekly_off"] == 360

    # Verify all single-time cells have missing out punch warnings
    single_warnings = [
        d["warnings"]
        for emp in s_data["employees"]
        for d in emp["days"]
        if d["missing_out_punch"]
    ]
    assert len(single_warnings) == 26
    assert all("missing out punch" in ws[0].lower() for ws in single_warnings)

    # Verify in+out cells have positive working_minutes and no missing-out flag
    in_out_days = [
        d
        for emp in s_data["employees"]
        for d in emp["days"]
        if "\n" in d["raw"] and d["write_action"] in ("create", "update")
    ]
    assert len(in_out_days) == 141
    assert all((d["working_minutes"] or 0) > 0 for d in in_out_days)

    # 2. Choosing Saturday (5) as weekly off turns exactly 48 'A' cells into 'weekly_off'
    # 12 employees x 4 Saturdays in Nov 2026 = 48 cells
    sat_sun = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": demo["file_name"],
            "weekly_off_days": [5, 6],
            "replace_imported": False,
            "grid": demo["grid"],
        },
    )
    assert sat_sun.status_code == 200
    ss_data = sat_sun.json()
    assert ss_data["totals"]["weekly_off"] - s_data["totals"]["weekly_off"] == 48
    assert s_data["totals"]["absent"] - ss_data["totals"]["absent"] == 48
    assert ss_data["totals"]["weekly_off"] == 108
    assert ss_data["totals"]["absent"] == 85

    # 2nd/4th Saturday pattern turns 24 'A' cells (2 Saturdays x 12) into weekly_off
    pattern_chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": demo["file_name"],
            "weekly_off_days": [6],
            "weekly_off_pattern": {"SA": [2, 4]},
            "replace_imported": False,
            "grid": demo["grid"],
        },
    )
    assert pattern_chk.status_code == 200
    assert pattern_chk.json()["totals"]["weekly_off"] == 60 + 24

    # 3. With shift configured, in+out checks working minutes and late, and leave/app days are protected
    shift = WorkShift(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Standard 9:30",
        start_time=time(9, 30),
        end_time=time(18, 30),
        grace_period_minutes=15,
        half_day_hours=4.0,
        full_day_hours=8.0,
        is_default=True,
    )
    db_session.add(shift)

    emp1_id = uuid.UUID(workers["1"]["id"])
    emp2_id = uuid.UUID(workers["2"]["id"])
    # Pick a working day where Emp 1 has an attendance record or A, and a day with app clock-in
    emp1_preview = next(e for e in s_data["employees"] if e["emp_code"] == "1")
    first_absent_day = next(d["day"] for d in emp1_preview["days"] if d["status"] == "absent")
    first_present_day = next(d["day"] for d in emp1_preview["days"] if d["status"] == "present")

    plan = LeavePlan(organization_id=TEST_ORG_ID, code="EL", name="Earned Leave")
    db_session.add(plan)
    await db_session.flush()
    db_session.add(
        LeaveRequest(
            organization_id=TEST_ORG_ID,
            worker_id=emp1_id,
            leave_plan_id=plan.id,
            start_date=date(2026, 11, first_absent_day),
            end_date=date(2026, 11, first_absent_day),
            days_count=1,
            reason="Leave",
            status="approved",
        )
    )
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=emp1_id,
            work_date=date(2026, 11, first_present_day),
            clock_in_time=datetime(2026, 11, first_present_day, 3, 55, tzinfo=timezone.utc),
            status="present",
            source="app",
        )
    )
    # Pre-existing imported record on emp2 day 2 to verify replace_imported behavior
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=emp2_id,
            work_date=date(2026, 11, 2),
            status="holiday",
            notes="Old import",
            source="import",
        )
    )
    await db_session.commit()

    full_chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": demo["file_name"],
            "weekly_off_days": [5, 6],
            "replace_imported": False,
            "grid": demo["grid"],
        },
    )
    assert full_chk.status_code == 200
    f_data = full_chk.json()
    assert f_data["totals"]["late"] > 0
    e1_days = {d["day"]: d for d in next(e for e in f_data["employees"] if e["emp_code"] == "1")["days"]}
    assert e1_days[first_absent_day]["write_action"] == "skip"
    assert "approved leave" in e1_days[first_absent_day]["warnings"][0].lower()
    assert e1_days[first_present_day]["write_action"] == "skip"
    assert "app" in e1_days[first_present_day]["warnings"][0].lower()

    e2_days = {d["day"]: d for d in next(e for e in f_data["employees"] if e["emp_code"] == "2")["days"]}
    assert e2_days[2]["write_action"] == "skip"

    # Run import with replace_imported=False
    run1 = await async_client.post(f"/v1/worker-imports/{f_data['worker_import']['id']}/run", json={})
    assert run1.status_code == 200
    assert run1.json()["status"] == "imported"
    db_session.expire_all()
    emp2_nov2 = (
        await db_session.execute(
            select(DailyAttendance).where(DailyAttendance.worker_id == emp2_id, DailyAttendance.work_date == date(2026, 11, 2))
        )
    ).scalar_one()
    assert emp2_nov2.status == "holiday"  # NOT replaced when replace_imported=False
    emp1_app = (
        await db_session.execute(
            select(DailyAttendance).where(
                DailyAttendance.worker_id == emp1_id, DailyAttendance.work_date == date(2026, 11, first_present_day)
            )
        )
    ).scalar_one()
    assert emp1_app.source == "app"
    # An imported day with only an in-time keeps its "missing out punch" flag for HR to fix (W-A3).
    single_punch_days = (
        await db_session.execute(
            select(DailyAttendance).where(
                DailyAttendance.source == "import",
                DailyAttendance.clock_in_time.is_not(None),
                DailyAttendance.clock_out_time.is_(None),
            )
        )
    ).scalars().all()
    assert single_punch_days
    assert all("Missing out punch" in (d.notes or "") for d in single_punch_days)

    # Re-import with replace_imported=True replaces source='import' but NEVER overwrites source='app' or approved leave
    re_chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": demo["file_name"],
            "weekly_off_days": [5, 6],
            "replace_imported": True,
            "grid": demo["grid"],
        },
    )
    assert re_chk.status_code == 200
    re_e1_days = {d["day"]: d for d in next(e for e in re_chk.json()["employees"] if e["emp_code"] == "1")["days"]}
    assert re_e1_days[first_absent_day]["write_action"] == "skip"
    assert re_e1_days[first_present_day]["write_action"] == "skip"
    re_e2_days = {d["day"]: d for d in next(e for e in re_chk.json()["employees"] if e["emp_code"] == "2")["days"]}
    assert re_e2_days[2]["write_action"] == "update"

    run2 = await async_client.post(f"/v1/worker-imports/{re_chk.json()['worker_import']['id']}/run", json={})
    assert run2.status_code == 200
    db_session.expire_all()
    emp2_nov2_after = (
        await db_session.execute(
            select(DailyAttendance).where(DailyAttendance.worker_id == emp2_id, DailyAttendance.work_date == date(2026, 11, 2))
        )
    ).scalar_one()
    assert emp2_nov2_after.notes != "Old import"
    assert emp2_nov2_after.source == "import"
    emp1_leave_row = (
        await db_session.execute(
            select(DailyAttendance).where(
                DailyAttendance.worker_id == emp1_id, DailyAttendance.work_date == date(2026, 11, first_absent_day)
            )
        )
    ).scalar_one_or_none()
    assert emp1_leave_row is None
    assert notified == []
    assert (await db_session.execute(select(func.count()).select_from(OvertimeRecord))).scalar_one() == 0


async def test_nov26_demo_month_length_bad_row_rollback_and_scope_refusal(
    async_client: httpx.AsyncClient, db_session, identity
):
    unit_in = identity.add_unit("IN_UNIT", "In Scope Unit")
    unit_out = identity.add_unit("OUT_UNIT", "Out of Scope Unit")
    await _seed_12_demo_employees(async_client, unit_main=unit_in, unit_other=unit_out, other_codes={"12"})
    demo = _load_demo()

    # 1. Month length check: adding day 31 column for November refuses with 422
    bad_month_grid = deepcopy(demo["grid"])
    bad_month_grid[8].append("31")
    for row in bad_month_grid[9:]:
        if row and row[0].strip().isdigit():
            row.append("A")
    res_31 = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={"file_name": demo["file_name"], "weekly_off_days": [5, 6], "grid": bad_month_grid},
    )
    assert res_31.status_code == 422

    # 2. One bad row (corrupt cell on Employee 12) -> 0 attendance rows written across ALL 12 employees
    bad_cell_grid = deepcopy(demo["grid"])
    # Employee 12 is row index 21
    assert bad_cell_grid[21][0].strip() == "12"
    bad_cell_grid[21][4] = "CORRUPT_VALUE"
    bad_chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={"file_name": demo["file_name"], "weekly_off_days": [5, 6], "grid": bad_cell_grid},
    )
    assert bad_chk.status_code == 200
    assert bad_chk.json()["worker_import"]["error_rows"] == 1
    bad_run = await async_client.post(f"/v1/worker-imports/{bad_chk.json()['worker_import']['id']}/run", json={})
    assert bad_run.status_code == 409
    assert (await db_session.execute(select(func.count()).select_from(DailyAttendance))).scalar_one() == 0

    # 3. Employee out of caller's ATTENDANCE_MANAGE unit scope is refused
    saved = app.dependency_overrides[get_actor]
    try:
        async def in_unit_manager() -> Actor:
            return Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="Unit Manager",
                is_superuser=False,
                permissions=frozenset([permissions.ATTENDANCE_MANAGE]),
                unit_scopes={permissions.ATTENDANCE_MANAGE: frozenset([unit_in])},
            )

        app.dependency_overrides[get_actor] = in_unit_manager
        scope_chk = await async_client.post(
            "/v1/worker-imports/attendance/check",
            json={"file_name": demo["file_name"], "weekly_off_days": [5, 6], "grid": demo["grid"]},
        )
        assert scope_chk.status_code == 200
        sc_data = scope_chk.json()
        assert sc_data["worker_import"]["error_rows"] == 1
        emp12 = next(e for e in sc_data["employees"] if e["emp_code"] == "12")
        assert emp12["action"] == "error"
        assert "outside your attendance scope" in emp12["errors"][0]["message"].lower()

        refused_run = await async_client.post(f"/v1/worker-imports/{sc_data['worker_import']['id']}/run", json={})
        assert refused_run.status_code == 409
        assert (await db_session.execute(select(func.count()).select_from(DailyAttendance))).scalar_one() == 0
    finally:
        app.dependency_overrides[get_actor] = saved
