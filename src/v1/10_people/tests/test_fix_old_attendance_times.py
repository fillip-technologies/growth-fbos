"""Tests for the one-off IST -> UTC attendance timestamp fix (gap plan G11)."""

from datetime import date, datetime, timezone
import os
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import select

from models.attendance import AttendanceRegularization, DailyAttendance
from models.worker import Worker
from services.attendance_tz_fix import (
    fix_old_attendance_times,
    parse_cutoff,
    parse_source_zone,
)
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b9999")


async def _make_worker(db_session, org_id: uuid.UUID = TEST_ORG_ID) -> Worker:
    worker = Worker(
        id=uuid.uuid4(),
        organization_id=org_id,
        worker_code=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Asha",
        last_name="Verma",
        work_email=f"{uuid.uuid4().hex[:8]}@example.test",
        designation="Engineer",
        date_of_joining=date(2025, 1, 1),
    )
    db_session.add(worker)
    await db_session.flush()
    return worker


async def test_report_mode_counts_only_and_apply_converts_ist_wall_clock_to_utc(db_session):
    w1 = await _make_worker(db_session)
    w2 = await _make_worker(db_session, org_id=OTHER_ORG_ID)

    # Pre-R9 rows: stored as naive IST wall-clock times before 2026-12-09.
    old_att = DailyAttendance(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=w1.id,
        work_date=date(2026, 12, 8),
        clock_in_time=datetime(2026, 12, 8, 9, 30),
        clock_out_time=datetime(2026, 12, 8, 18, 30),
        working_minutes=540,
        status="present",
    )
    old_clock_out_only = DailyAttendance(
        id=uuid.uuid4(),
        organization_id=OTHER_ORG_ID,
        worker_id=w2.id,
        work_date=date(2026, 12, 7),
        clock_in_time=None,
        clock_out_time=datetime(2026, 12, 7, 19, 0),
        working_minutes=0,
        status="present",
    )
    absent_no_times = DailyAttendance(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=w1.id,
        work_date=date(2026, 12, 6),
        clock_in_time=None,
        clock_out_time=None,
        working_minutes=0,
        status="absent",
    )
    post_cutoff_att = DailyAttendance(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=w1.id,
        work_date=date(2026, 12, 9),
        clock_in_time=datetime(2026, 12, 9, 4, 0),  # already UTC (09:30 IST)
        clock_out_time=datetime(2026, 12, 9, 13, 0),
        working_minutes=540,
        status="present",
    )
    old_reg = AttendanceRegularization(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=w1.id,
        attendance_id=old_att.id,
        work_date=date(2026, 12, 8),
        requested_clock_in=datetime(2026, 12, 8, 10, 0),
        requested_clock_out=datetime(2026, 12, 8, 18, 45),
        reason="Forgot punch",
        status="pending",
    )
    post_cutoff_reg = AttendanceRegularization(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=w1.id,
        work_date=date(2026, 12, 9),
        requested_clock_in=datetime(2026, 12, 9, 4, 30),
        requested_clock_out=datetime(2026, 12, 9, 13, 30),
        reason="Post R9",
        status="pending",
    )
    db_session.add_all([old_att, old_clock_out_only, absent_no_times, post_cutoff_att, old_reg, post_cutoff_reg])
    await db_session.commit()

    old_att_id = old_att.id
    old_clock_out_only_id = old_clock_out_only.id
    post_cutoff_att_id = post_cutoff_att.id
    old_reg_id = old_reg.id
    post_cutoff_reg_id = post_cutoff_reg.id

    cutoff = parse_cutoff("2026-12-09", parse_source_zone("Asia/Kolkata"))

    # 1. Default report mode leaves every timestamp untouched.
    report = await fix_old_attendance_times(db_session, cutoff, apply=False)
    assert report.attendance_rows == 2
    assert report.regularization_rows == 1
    assert report.total_rows == 3
    assert report.applied is False

    refreshed_old = await db_session.get(DailyAttendance, old_att_id)
    assert refreshed_old.clock_in_time.replace(tzinfo=None) == datetime(2026, 12, 8, 9, 30)

    # 2. Organization filter narrows the scope cleanly.
    org_report = await fix_old_attendance_times(db_session, cutoff, organization_id=TEST_ORG_ID, apply=False)
    assert org_report.attendance_rows == 1
    assert org_report.regularization_rows == 1

    # 3. Apply mode converts affected IST wall-clock rows to UTC and leaves post-cutoff rows alone.
    applied = await fix_old_attendance_times(db_session, cutoff, apply=True)
    assert applied.attendance_rows == 2
    assert applied.regularization_rows == 1
    assert applied.applied is True

    db_session.expire_all()
    att1 = await db_session.get(DailyAttendance, old_att_id)
    att2 = await db_session.get(DailyAttendance, old_clock_out_only_id)
    att_post = await db_session.get(DailyAttendance, post_cutoff_att_id)
    reg1 = await db_session.get(AttendanceRegularization, old_reg_id)
    reg_post = await db_session.get(AttendanceRegularization, post_cutoff_reg_id)

    assert att1.clock_in_time.replace(tzinfo=None) == datetime(2026, 12, 8, 4, 0)
    assert att1.clock_out_time.replace(tzinfo=None) == datetime(2026, 12, 8, 13, 0)
    assert att2.clock_in_time is None
    assert att2.clock_out_time.replace(tzinfo=None) == datetime(2026, 12, 7, 13, 30)
    assert att_post.clock_in_time.replace(tzinfo=None) == datetime(2026, 12, 9, 4, 0)
    assert reg1.requested_clock_in.replace(tzinfo=None) == datetime(2026, 12, 8, 4, 30)
    assert reg1.requested_clock_out.replace(tzinfo=None) == datetime(2026, 12, 8, 13, 15)
    assert reg_post.requested_clock_in.replace(tzinfo=None) == datetime(2026, 12, 9, 4, 30)


async def test_cli_script_runs_against_scratch_sqlite_file(tmp_path):
    """Exercise the CLI entrypoint end-to-end against a scratch SQLite DB via DATABASE_URL."""
    import sqlite3

    from database.base import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    db_file = tmp_path / "scratch_people.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        worker = await _make_worker(session)
        att_id = uuid.uuid4()
        session.add(
            DailyAttendance(
                id=att_id,
                organization_id=TEST_ORG_ID,
                worker_id=worker.id,
                work_date=date(2026, 12, 5),
                clock_in_time=datetime(2026, 12, 5, 9, 45),
                clock_out_time=datetime(2026, 12, 5, 18, 15),
                working_minutes=510,
                status="present",
            )
        )
        await session.commit()
    await engine.dispose()

    people_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "DATABASE_URL": db_url}

    dry_run = subprocess.run(
        [sys.executable, "fix_old_attendance_times.py", "--before", "2026-12-09"],
        cwd=people_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "1 row(s) would be converted to UTC" in dry_run.stdout

    apply_run = subprocess.run(
        [sys.executable, "fix_old_attendance_times.py", "--before", "2026-12-09", "--apply"],
        cwd=people_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "1 row(s) converted to UTC" in apply_run.stdout

    with sqlite3.connect(db_file) as conn:
        cin, cout = conn.execute("SELECT clock_in_time, clock_out_time FROM daily_attendance").fetchone()
    assert cin.startswith("2026-12-05 04:15:00")
    assert cout.startswith("2026-12-05 12:45:00")
