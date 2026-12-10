"""Tests for AI-4: unknown machine code hints and transactional code_map saving."""

from datetime import date, datetime, time, timezone
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from dependencies import get_actor
from main import app
from models.absence import LeavePlan, LeaveRequest
from models.attendance import DailyAttendance, WorkShift
from models.worker import Worker
import permissions
from services import attendance_import
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_unmatched_code_hint_and_code_map_saved_atomically_on_run(
    async_client: httpx.AsyncClient, db_session, identity
):
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    shift = WorkShift(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="Default",
        start_time=time(9, 30),
        end_time=time(18, 30),
        grace_period_minutes=15,
        half_day_hours=4.0,
        full_day_hours=8.0,
        is_default=True,
    )
    db_session.add(shift)

    payal = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-012",
                "first_name": "Payal",
                "last_name": "Sharma",
                "work_email": "payal.ai4@co.com",
                "designation": "Designer",
                "date_of_joining": "2026-01-01",
            },
        )
    ).json()
    other = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-099",
                "attendance_code": "99",
                "first_name": "Rohan",
                "last_name": "Das",
                "work_email": "rohan.ai4@co.com",
                "designation": "Developer",
                "date_of_joining": "2026-01-01",
            },
        )
    ).json()

    # Payal has approved leave on Nov 3 -> must stay protected when code_map resolves on /run!
    plan = LeavePlan(organization_id=TEST_ORG_ID, code="SL", name="Sick Leave")
    db_session.add(plan)
    await db_session.flush()
    db_session.add(
        LeaveRequest(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(payal["id"]),
            leave_plan_id=plan.id,
            start_date=date(2026, 11, 3),
            end_date=date(2026, 11, 3),
            days_count=1,
            reason="Fever",
            status="approved",
        )
    )
    await db_session.commit()

    grid = [
        ["Monthly Attendance Report\nFor the Month of : November-2026"],
        ["Emp Code", "Emp Name", "2", "3"],
        ["12", "Payal S", "10:00\n19:00", "A"],  # unknown code, hint should suggest Payal Sharma
        ["99", "Rohan Das", "09:30\n18:30", "09:30\n18:30"],
    ]

    chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={"file_name": "nov.xls", "weekly_off_days": [6], "grid": grid},
    )
    assert chk.status_code == 200, chk.text
    chk_data = chk.json()
    assert len(chk_data["unmatched_codes"]) == 1
    hint = chk_data["unmatched_codes"][0]
    assert hint["emp_code"] == "12"
    assert hint["suggested_worker"]["worker_id"] == payal["id"]
    assert chk_data["employees"][0]["worker_id"] is None
    assert chk_data["employees"][0]["action"] == "error"

    # Without code_map, /run refuses (409)
    no_map_run = await async_client.post(f"/v1/worker-imports/{chk_data['worker_import']['id']}/run", json={})
    assert no_map_run.status_code == 409

    # Run with code_map={"12": payal.id} succeeds, saves attendance_code='12' + attendance rows together
    mapped_run = await async_client.post(
        f"/v1/worker-imports/{chk_data['worker_import']['id']}/run",
        json={"code_map": {"12": payal["id"]}},
    )
    assert mapped_run.status_code == 200, mapped_run.text
    assert mapped_run.json()["status"] == "imported"

    db_session.expire_all()
    payal_db = await db_session.get(Worker, uuid.UUID(payal["id"]))
    assert payal_db.attendance_code == "12"

    payal_att = (
        await db_session.execute(select(DailyAttendance).where(DailyAttendance.worker_id == uuid.UUID(payal["id"])))
    ).scalars().all()
    # Nov 2 written with lateness (10:00 > 09:45 -> is_late=True, late_minutes=30); Nov 3 skipped (approved leave)!
    assert len(payal_att) == 1
    assert payal_att[0].work_date == date(2026, 11, 2)
    assert payal_att[0].is_late is True and payal_att[0].late_minutes == 30

    # Next month matches Payal automatically without code_map!
    dec_chk = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": "dec.xls",
            "weekly_off_days": [6],
            "grid": [
                ["Monthly Attendance Report\nFor the Month of : December-2026"],
                ["Emp Code", "Emp Name", "1"],
                ["12", "Payal S", "09:30\n18:30"],
            ],
        },
    )
    assert dec_chk.status_code == 200
    assert dec_chk.json()["unmatched_codes"] == []
    assert dec_chk.json()["employees"][0]["worker_id"] == payal["id"]
    assert other["id"] != payal["id"]


async def test_code_map_collision_scope_and_atomic_rollback(
    async_client: httpx.AsyncClient, db_session, identity, monkeypatch
):
    unit_a = identity.add_unit("UNIT_A", "Unit A")
    unit_b = identity.add_unit("UNIT_B", "Unit B")

    w_a = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-A",
                "attendance_code": "50",  # 50 already taken by w_a
                "first_name": "Alice",
                "last_name": "Roy",
                "work_email": "alice.ai4@co.com",
                "designation": "Staff",
                "date_of_joining": "2026-01-01",
                "unit_id": str(unit_a),
            },
        )
    ).json()
    w_b = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-B",
                "first_name": "Bob",
                "last_name": "Sen",
                "work_email": "bob.ai4@co.com",
                "designation": "Staff",
                "date_of_joining": "2026-01-01",
                "unit_id": str(unit_a),
            },
        )
    ).json()
    w_out = (
        await async_client.post(
            "/v1/workers",
            json={
                "worker_code": "EMP-C",
                "first_name": "Bob",
                "last_name": "Sen",
                "work_email": "bob.out.ai4@co.com",
                "designation": "Staff",
                "date_of_joining": "2026-01-01",
                "unit_id": str(unit_b),
            },
        )
    ).json()

    # 1. Collision: another worker already holds attendance_code='50'; mapping '50' -> w_b is a row error
    col_check = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": "col.xls",
            "weekly_off_days": [6],
            "code_map": {"50": w_b["id"]},
            "grid": [
                ["Monthly Attendance Report\nFor the Month of : November-2026"],
                ["Emp Code", "Emp Name", "2"],
                ["50", "Bob Sen", "09:30\n18:30"],
            ],
        },
    )
    assert col_check.status_code == 200
    col_data = col_check.json()
    assert col_data["worker_import"]["error_rows"] == 1
    assert "already assigned" in col_data["employees"][0]["errors"][0]["message"].lower()

    # And trying to assign conflicting code on /run returns 409 and changes neither w_a nor w_b
    chk_new_code = await async_client.post(
        "/v1/worker-imports/attendance/check",
        json={
            "file_name": "newcode.xls",
            "weekly_off_days": [6],
            "grid": [
                ["Monthly Attendance Report\nFor the Month of : November-2026"],
                ["Emp Code", "Emp Name", "2"],
                ["60", "Bob Sen", "09:30\n18:30"],
                ["61", "Alice Roy", "09:30\n18:30"],
            ],
        },
    )
    job_id = chk_new_code.json()["worker_import"]["id"]
    # Two different codes pointing to the same worker_id (w_b) -> row error -> 409, nothing written
    dup_run = await async_client.post(
        f"/v1/worker-imports/{job_id}/run",
        json={"code_map": {"60": w_b["id"], "61": w_b["id"]}},
    )
    assert dup_run.status_code == 409
    db_session.expire_all()
    assert (await db_session.get(Worker, uuid.UUID(w_b["id"]))).attendance_code is None
    assert (await db_session.execute(select(func.count()).select_from(DailyAttendance))).scalar_one() == 0

    # 2. Scope isolation: scoped manager only in UNIT_A cannot see UNIT_B worker in suggestions and cannot map them
    saved = app.dependency_overrides[get_actor]
    try:
        async def scoped_unit_a() -> Actor:
            return Actor(
                user_id=TEST_USER_ID,
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="Unit A Mgr",
                is_superuser=False,
                permissions=frozenset([permissions.ATTENDANCE_MANAGE]),
                unit_scopes={permissions.ATTENDANCE_MANAGE: frozenset([unit_a])},
            )

        app.dependency_overrides[get_actor] = scoped_unit_a
        sc_chk = await async_client.post(
            "/v1/worker-imports/attendance/check",
            json={
                "file_name": "scope.xls",
                "weekly_off_days": [6],
                "code_map": {"77": w_out["id"]},
                "grid": [
                    ["Monthly Attendance Report\nFor the Month of : November-2026"],
                    ["Emp Code", "Emp Name", "2"],
                    ["77", "Bob Sen", "09:30\n18:30"],
                    ["78", "Zed", "09:30\n18:30"],
                ],
            },
        )
        assert sc_chk.status_code == 200
        assert sc_chk.json()["employees"][0]["action"] == "error"
        assert "outside your scope" in sc_chk.json()["employees"][0]["errors"][0]["message"].lower()
    finally:
        app.dependency_overrides[get_actor] = saved

    # 3. Transaction atomicity: if DB error occurs inside write phase, neither worker.attendance_code nor attendance persists
    valid_chk = (
        await async_client.post(
            "/v1/worker-imports/attendance/check",
            json={
                "file_name": "atom.xls",
                "weekly_off_days": [6],
                "code_map": {"88": w_b["id"]},
                "grid": [
                    ["Monthly Attendance Report\nFor the Month of : November-2026"],
                    ["Emp Code", "Emp Name", "2"],
                    ["88", "Bob Sen", "09:30\n18:30"],
                ],
            },
        )
    ).json()

    real_writer = attendance_import.write_attendance_rows

    async def boom_after_write(session, actor, job):
        await real_writer(session, actor, job)
        raise IntegrityError("boom", params=None, orig=Exception("boom"))

    monkeypatch.setattr(attendance_import, "write_attendance_rows", boom_after_write)
    fail_run = await async_client.post(
        f"/v1/worker-imports/{valid_chk['worker_import']['id']}/run",
        json={},
    )
    assert fail_run.status_code == 500
    db_session.expire_all()
    assert (await db_session.get(Worker, uuid.UUID(w_b["id"]))).attendance_code is None
    assert (await db_session.execute(select(func.count()).select_from(DailyAttendance))).scalar_one() == 0
    assert w_a["id"] != w_b["id"]
