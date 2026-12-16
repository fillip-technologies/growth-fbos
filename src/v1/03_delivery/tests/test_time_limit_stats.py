"""
GET /tasks/time-limits/summary: open and finished SLA clock counts, units and task types worst
first, top breached open tasks, sub-unit scope, own-records visibility, truncation and working hours.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
import permissions
from services import time_limit_stats
from services.identity_client import Actor
from services.tasks import TaskFilters
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import ADMIN, act_as, me  # noqa: F401
from tests.test_smoke import BASE, create_task, ok
from tests.test_working_hours import TEAM as CALENDAR_TEAM, identity_calendars, turn_on  # noqa: F401

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
PERIOD = {"from": "2026-11-01", "to": "2026-11-30"}


async def _add_timed_type(
    client,
    code: str,
    name: str,
    *,
    response: dict | None = None,
    resolution: dict | None = None,
) -> dict:
    payload: dict = {"code": code, "name": name}
    if response is not None:
        payload["response_sla_minutes"] = response
    if resolution is not None:
        payload["resolution_sla_minutes"] = resolution
    return await ok(await client.post(f"{BASE}/task-types", json=payload), 201)


async def _patch_task(db_session: AsyncSession, task: dict, **values) -> None:
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(task["id"])).values(**values))
    await db_session.commit()


async def test_counts_every_clock_state_units_types_and_breached_open(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    unit_ok, unit_bad = uuid.uuid4(), uuid.uuid4()
    fast_type = await _add_timed_type(
        admin,
        "fast_sla",
        "Fast SLA",
        response={"p3": 60},
        resolution={"p3": 120},
    )
    slow_type = await _add_timed_type(
        admin,
        "slow_sla",
        "Slow SLA",
        response={"p3": 60},
        resolution={"p3": 240},
    )
    no_limit_type = await _add_timed_type(admin, "no_sla", "No SLA")

    # 1. Open running (created 30 min ago, responded -> response met, resolution 25% -> running)
    t_running = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_ok))
    await _patch_task(
        db_session,
        t_running,
        created_at=NOW - timedelta(minutes=30),
        attributes={"responded_at": (NOW - timedelta(minutes=20)).isoformat()},
    )

    # 2. Open at risk (created 100 min ago, target 120 -> 83.3% >= 75%)
    t_at_risk = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_ok))
    await _patch_task(db_session, t_at_risk, created_at=NOW - timedelta(minutes=100))

    # 3. Open breached on unit_bad (created 360 min ago on slow_sla target 240 -> 150%)
    t_breached_a = await create_task(admin, title="Breached A", task_type_code="slow_sla", owning_unit_id=str(unit_bad))
    await _patch_task(db_session, t_breached_a, created_at=NOW - timedelta(minutes=360))

    # 4. More breached open task on unit_bad (created 300 min ago on fast_sla target 120 -> 250%)
    t_breached_b = await create_task(admin, title="Breached B", task_type_code="fast_sla", owning_unit_id=str(unit_bad))
    await _patch_task(db_session, t_breached_b, created_at=NOW - timedelta(minutes=300))

    # 5. Open paused (resolution paused, response still running -> created 10 min ago)
    t_paused = await create_task(admin, task_type_code="slow_sla", owning_unit_id=str(unit_ok))
    await _patch_task(
        db_session,
        t_paused,
        status="blocked",
        created_at=NOW - timedelta(minutes=10),
        attributes={"sla_paused_since": (NOW - timedelta(minutes=5)).isoformat()},
    )

    # 6. Finished inside period: met both (60 min, target 120)
    t_met = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_ok))
    await _patch_task(
        db_session,
        t_met,
        status="done",
        created_at=NOW - timedelta(days=5, minutes=60),
        completed_at=NOW - timedelta(days=5),
        attributes={"responded_at": (NOW - timedelta(days=5, minutes=30)).isoformat()},
    )

    # 7. Finished inside period: missed resolution (300 min, target 120), met response (20 min)
    t_missed = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_bad))
    await _patch_task(
        db_session,
        t_missed,
        status="done",
        created_at=NOW - timedelta(days=3, minutes=300),
        completed_at=NOW - timedelta(days=3),
        attributes={"responded_at": (NOW - timedelta(days=3, minutes=280)).isoformat()},
    )

    # 8. Finished outside period (October): must be ignored
    t_old = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_ok))
    await _patch_task(
        db_session,
        t_old,
        status="done",
        created_at=datetime(2026, 10, 10, 10, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 10, 10, 11, 0, tzinfo=timezone.utc),
    )

    # 9. Cancelled task: ignored by clocks (no_limit)
    t_cancelled = await create_task(admin, task_type_code="fast_sla", owning_unit_id=str(unit_ok))
    await _patch_task(db_session, t_cancelled, status="cancelled")

    # 10. Task type without SLA limits
    await create_task(admin, task_type_code="no_sla", owning_unit_id=str(unit_ok))

    summary = await time_limit_stats.time_limit_summary(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        TaskFilters(),
        datetime.fromisoformat(PERIOD["from"]).date(),
        datetime.fromisoformat(PERIOD["to"]).date(),
        now=NOW,
    )

    assert summary.truncated is False
    assert summary.working_hours is False
    assert summary.resolution.model_dump() == {
        "open_running": 1,
        "open_at_risk": 1,
        "open_breached": 2,
        "open_paused": 1,
        "met": 1,
        "missed": 1,
        "met_pct": 50.0,
        "no_limit": 1,
    }
    assert summary.response.model_dump() == {
        "open_running": 1,
        "open_at_risk": 0,
        "open_breached": 3,
        "open_paused": 0,
        "met": 3,
        "missed": 0,
        "met_pct": 100.0,
        "no_limit": 1,
    }
    # Worst unit first: unit_bad has 2 open_breached and 0% met_pct
    assert [u.unit_id for u in summary.units] == [unit_bad, unit_ok]
    assert summary.units[0].resolution.open_breached == 2
    assert summary.units[0].resolution.met_pct == 0.0
    assert summary.units[1].resolution.met_pct == 100.0

    # Worst task type first: fast_sla (1 open_breached, 50% met_pct) and slow_sla (1 open_breached, None met_pct)
    assert [t.task_type_id for t in summary.task_types] == [
        uuid.UUID(fast_type["id"]),
        uuid.UUID(slow_type["id"]),
        uuid.UUID(no_limit_type["id"]),
    ]

    # Most over first: Breached B (250%) before Breached A (150%)
    assert [b.id for b in summary.breached_open] == [uuid.UUID(t_breached_b["id"]), uuid.UUID(t_breached_a["id"])]
    assert summary.breached_open[0].consumed_pct == 250.0
    assert summary.breached_open[1].consumed_pct == 150.0


async def test_empty_period_returns_null_met_pct_and_route_validates_period(act_as):
    admin = act_as(ADMIN)
    await create_task(admin, task_type_code="task")  # built-in "task" has no SLA limits

    body = await ok(await admin.get(f"{BASE}/tasks/time-limits/summary", params=PERIOD))
    assert body["from"] == "2026-11-01"
    assert body["to"] == "2026-11-30"
    assert body["resolution"]["met_pct"] is None
    assert body["resolution"]["no_limit"] == 1

    bad_order = await admin.get(f"{BASE}/tasks/time-limits/summary", params={"from": "2026-11-30", "to": "2026-11-01"})
    too_long = await admin.get(f"{BASE}/tasks/time-limits/summary", params={"from": "2025-01-01", "to": "2026-11-01"})
    assert bad_order.status_code == 422 and bad_order.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert too_long.status_code == 422 and too_long.json()["detail"]["code"] == "VALIDATION_ERROR"


async def test_include_sub_units_and_own_records_only(act_as, people):
    admin = act_as(ADMIN)
    dept = people.add_unit("Engineering", code="ENG")
    team_a = people.add_unit("Backend", code="BE", parent_id=dept)
    other_dept = people.add_unit("Sales", code="SLS")

    await _add_timed_type(admin, "timed", "Timed", resolution={"p3": 120})
    my_id = me(frozenset()).user_id

    await create_task(admin, task_type_code="timed", owning_unit_id=str(dept), assignee_user_id=str(my_id))
    await create_task(admin, task_type_code="timed", owning_unit_id=str(team_a), assignee_user_id=str(uuid.uuid4()))
    await create_task(admin, task_type_code="timed", owning_unit_id=str(other_dept), assignee_user_id=str(uuid.uuid4()))

    exact = await ok(await admin.get(f"{BASE}/tasks/time-limits/summary", params={**PERIOD, "owning_unit_id": str(dept)}))
    assert exact["resolution"]["open_running"] == 1

    tree = await ok(
        await admin.get(
            f"{BASE}/tasks/time-limits/summary",
            params={**PERIOD, "owning_unit_id": str(dept), "include_sub_units": "true"},
        )
    )
    assert tree["resolution"]["open_running"] == 2
    assert len(tree["units"]) == 2

    own_only = act_as(me(own_records_only=frozenset({permissions.TASK_READ, permissions.WORK_UNIT_READ})))
    mine = await ok(
        await own_only.get(
            f"{BASE}/tasks/time-limits/summary",
            params={**PERIOD, "owning_unit_id": str(dept), "include_sub_units": "true"},
        )
    )
    assert mine["resolution"]["open_running"] == 1


async def test_scan_cap_truncates_oldest_open_first(act_as, db_session: AsyncSession, monkeypatch):
    admin = act_as(ADMIN)
    await _add_timed_type(admin, "capped", "Capped", resolution={"p3": 120})
    monkeypatch.setattr(time_limit_stats, "SCAN_LIMIT", 2)

    oldest = await create_task(admin, title="Oldest open", task_type_code="capped")
    await _patch_task(db_session, oldest, created_at=NOW - timedelta(hours=10))
    middle = await create_task(admin, title="Middle open", task_type_code="capped")
    await _patch_task(db_session, middle, created_at=NOW - timedelta(hours=5))
    newest = await create_task(admin, title="Newest open", task_type_code="capped")
    await _patch_task(db_session, newest, created_at=NOW - timedelta(minutes=10))

    summary = await time_limit_stats.time_limit_summary(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        TaskFilters(),
        datetime.fromisoformat(PERIOD["from"]).date(),
        datetime.fromisoformat(PERIOD["to"]).date(),
        now=NOW,
    )
    assert summary.truncated is True
    assert summary.resolution.open_breached == 2
    assert summary.resolution.open_running == 0


async def test_working_hours_uses_team_calendar(act_as, db_session: AsyncSession, identity_calendars):
    admin = act_as(ADMIN)
    await turn_on(admin, working_hours=True)
    await _add_timed_type(admin, "wh_type", "Working hours", resolution={"p3": 120})

    # Created Saturday 3 Oct, checked Monday 5 Oct 10:00 UTC (1 working hour elapsed of 2h limit -> running).
    task = await create_task(admin, task_type_code="wh_type", owning_unit_id=str(CALENDAR_TEAM))
    await _patch_task(db_session, task, created_at=datetime(2026, 10, 3, 0, 0, tzinfo=timezone.utc))

    summary = await time_limit_stats.time_limit_summary(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        TaskFilters(),
        datetime(2026, 10, 1).date(),
        datetime(2026, 10, 31).date(),
        now=datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc),
    )
    assert summary.working_hours is True
    assert summary.resolution.open_running == 1
    assert summary.resolution.open_breached == 0
    assert identity_calendars.calls >= 1


async def test_response_counts_in_the_period_it_happened(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    await _add_timed_type(admin, "resp_type", "Response", response={"p3": 60}, resolution={"p3": 60 * 24 * 90})

    # Open, picked up in time in October: not November's response, and no longer on the response clock.
    picked_up_before = await create_task(admin, task_type_code="resp_type")
    await _patch_task(
        db_session,
        picked_up_before,
        status="in_progress",
        created_at=datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc),
        attributes={"responded_at": datetime(2026, 10, 20, 9, 30, tzinfo=timezone.utc).isoformat()},
    )
    # Open, picked up late in November: November's missed response.
    picked_up_late = await create_task(admin, task_type_code="resp_type")
    await _patch_task(
        db_session,
        picked_up_late,
        status="in_progress",
        created_at=datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc),
        attributes={"responded_at": datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc).isoformat()},
    )

    summary = await time_limit_stats.time_limit_summary(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        TaskFilters(),
        datetime.fromisoformat(PERIOD["from"]).date(),
        datetime.fromisoformat(PERIOD["to"]).date(),
        now=NOW,
    )
    assert summary.response.met == 0
    assert summary.response.missed == 1
    assert summary.response.no_limit == 0
    assert summary.response.open_running + summary.response.open_breached == 0
    # Both are still open on the resolution clock.
    assert summary.resolution.open_running == 2
