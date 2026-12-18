"""
GET /tasks/performance and /tasks/performance/team-average: figures checked against a hand
count on a seeded team, who may see whose figures, and the team average's privacy floor.
"""
from datetime import datetime, timezone
from typing import Optional
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_tracking import TaskReview, TaskStatusHistory
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_task, ok
from tests.test_working_hours import TEAM as CALENDAR_TEAM, identity_calendars, turn_on  # noqa: F401  (a fixture)

pytestmark = pytest.mark.asyncio

TEAM, OTHER_TEAM = uuid.uuid4(), uuid.uuid4()
ASHA, RAVI, MEERA, DEV = (uuid.uuid4() for _ in range(4))
PERIOD = {"from": "2026-11-01", "to": "2026-11-30"}  # 30 days; the previous period is 2 to 31 October


def at(day: int, month: int = 11, hour: int = 12) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=timezone.utc)


def person(user_id: uuid.UUID, *codes: str, units: Optional[dict] = None, teams=frozenset({TEAM})) -> Actor:
    return Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Someone",
        permissions=frozenset({permissions.TASK_READ, *codes}), unit_scopes=units or {}, member_unit_ids=teams,
    )


async def done_task(
    act_as, db_session: AsyncSession, assignee: Optional[uuid.UUID], completed: datetime, *,
    team: Optional[uuid.UUID] = TEAM, due: Optional[datetime] = None, original_due: Optional[datetime] = None,
    started: Optional[datetime] = None, review_round: int = 0, credited: Optional[uuid.UUID] = "same",
) -> uuid.UUID:
    task = await create_task(act_as(ADMIN), owning_unit_id=str(team) if team else None)
    task_id = uuid.UUID(task["id"])
    await db_session.execute(update(Task).where(Task.id == task_id).values(
        status="done", assignee_user_id=assignee, completed_at=completed, due_at=due, original_due_at=original_due,
        start_at=started, created_at=at(1, 10, 0), review_round=review_round,
        completed_by_assignee_id=assignee if credited == "same" else credited,
    ))
    await db_session.commit()
    return task_id


async def history(db_session: AsyncSession, task_id: uuid.UUID, from_status: str, to_status: str, when: datetime) -> None:
    db_session.add(TaskStatusHistory(task_id=task_id, from_status=from_status, to_status=to_status, changed_at=when))
    await db_session.commit()


async def review(db_session: AsyncSession, task_id: uuid.UUID, maker: uuid.UUID, result: str, rating: Optional[int], when: datetime) -> None:
    db_session.add(TaskReview(
        task_id=task_id, round=1, reviewer_id=DEV, maker_user_id=maker, result=result, rating=rating,
        feedback="ok", reviewed_at=when,
    ))
    await db_session.commit()


async def seed_asha(act_as, db_session: AsyncSession) -> None:
    """Asha's November, counted by hand in the test below."""
    # On time by its due date now, but late by the first one it was given; sent back once, then passed (rated 4 and 2).
    reworked = await done_task(
        act_as, db_session, ASHA, at(10), due=at(12), original_due=at(5), started=at(8), review_round=1,
    )
    await history(db_session, reworked, "submitted", "rework", at(9))
    await history(db_session, reworked, "submitted", "done", at(10))
    await review(db_session, reworked, ASHA, "fail", 2, at(9))
    await review(db_session, reworked, ASHA, "pass", 4, at(10))
    # Late, passed review the first time.
    late = await done_task(act_as, db_session, ASHA, at(20), due=at(15), original_due=at(15), started=at(19))
    await history(db_session, late, "in_review", "done", at(20))
    # No due date, never reviewed; she finished it and it was given to Ravi afterwards.
    await done_task(act_as, db_session, RAVI, at(25), started=at(24, hour=12), credited=ASHA)
    # Done before the period: in `previous`.
    await done_task(act_as, db_session, ASHA, at(20, 10), due=at(21, 10), started=at(20, 10, 10))
    # Her personal task (no team): in her own figures only.
    await done_task(act_as, db_session, ASHA, at(26), team=None, started=at(26, hour=10))
    # Someone else's work.
    await done_task(act_as, db_session, RAVI, at(11), due=at(30))


async def test_figures_match_a_hand_count(act_as, db_session):
    await seed_asha(act_as, db_session)

    mine = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))

    assert mine["scope"] == {"kind": "person", "user_id": str(ASHA), "unit_id": None, "date_from": "2026-11-01", "date_to": "2026-11-30"}
    assert (mine["completed"], mine["completed_with_due_date"], mine["on_time"], mine["on_time_pct"]) == (4, 2, 1, 50.0)
    assert (mine["completed_with_original_due_date"], mine["on_time_original"], mine["on_time_original_pct"]) == (2, 0, 0.0)
    assert (mine["reviewed"], mine["reworked"], mine["rework_rate_pct"], mine["sent_back"]) == (2, 1, 50.0, 1)
    assert (mine["average_rating"], mine["rating_count"]) == (3.0, 2)
    # 48 h, 24 h, 24 h and 2 h (the personal task) from start to done.
    assert mine["avg_completion_hours"] == 24.5
    assert mine["attribution_fallbacks"] == 0
    previous = mine["previous"]
    assert (previous["completed"], previous["on_time"], previous["on_time_pct"], previous["avg_completion_hours"]) == (1, 1, 100.0, 2.0)


async def test_an_empty_period_gives_zeros_and_nulls(act_as):
    empty = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))
    assert empty["completed"] == 0 and empty["sent_back"] == 0 and empty["rating_count"] == 0
    for field in ("on_time_pct", "on_time_original_pct", "avg_completion_hours", "rework_rate_pct", "average_rating"):
        assert empty[field] is None and empty["previous"][field] is None


async def test_a_team_counts_its_own_tasks(act_as, db_session):
    await seed_asha(act_as, db_session)
    team = await ok(await act_as(ADMIN).get(f"{BASE}/tasks/performance", params={**PERIOD, "owning_unit_id": str(TEAM)}))
    # Asha's three team tasks and Ravi's; not her personal one.
    assert team["completed"] == 4 and team["scope"]["kind"] == "team"


async def test_tasks_without_a_recorded_finisher_are_counted_as_fallbacks(act_as, db_session):
    await done_task(act_as, db_session, ASHA, at(10), credited=None)
    mine = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))
    assert (mine["completed"], mine["attribution_fallbacks"]) == (1, 1)


async def test_working_hours_time_only_the_working_day(act_as, db_session, identity_calendars):
    await turn_on(act_as(ADMIN), working_hours=True)
    # Monday 2 November 09:00 to Tuesday 3 November 18:00, UTC office hours 09:00-18:00: 18 working hours.
    await done_task(act_as, db_session, ASHA, at(3, hour=18), team=CALENDAR_TEAM, started=at(2, hour=9))
    mine = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))
    assert mine["avg_completion_hours"] == 18.0


async def test_working_hours_with_the_calendars_unknown_give_no_average(act_as, db_session):
    await turn_on(act_as(ADMIN), working_hours=True)
    await done_task(act_as, db_session, ASHA, at(3, hour=18), started=at(2, hour=9))
    mine = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))
    assert mine["completed"] == 1 and mine["avg_completion_hours"] is None


# --- Who may see whose figures ---------------------------------------------------


async def test_everyone_reads_their_own_figures_and_nobody_elses_without_the_permission(act_as):
    asha = act_as(person(ASHA))
    assert (await asha.get(f"{BASE}/tasks/performance", params={**PERIOD, "assignee": "me"})).status_code == 200
    assert (await asha.get(f"{BASE}/tasks/performance", params={**PERIOD, "assignee": str(ASHA)})).status_code == 200
    for other in ({"assignee": str(RAVI)}, {"owning_unit_id": str(TEAM)}):
        refused = await asha.get(f"{BASE}/tasks/performance", params={**PERIOD, **other})
        assert refused.status_code == 403 and refused.json()["detail"]["meta"]["required_permission"] == permissions.PERFORMANCE_READ


async def test_a_unit_limited_reader_sees_only_their_units(act_as, db_session):
    await done_task(act_as, db_session, RAVI, at(10), team=TEAM)
    await done_task(act_as, db_session, RAVI, at(11), team=OTHER_TEAM)
    lead = act_as(person(MEERA, permissions.PERFORMANCE_READ, units={permissions.PERFORMANCE_READ: frozenset({TEAM})}))

    assert (await lead.get(f"{BASE}/tasks/performance", params={**PERIOD, "owning_unit_id": str(TEAM)})).status_code == 200
    assert (await lead.get(f"{BASE}/tasks/performance", params={**PERIOD, "owning_unit_id": str(OTHER_TEAM)})).status_code == 403
    ravi = await ok(await lead.get(f"{BASE}/tasks/performance", params={**PERIOD, "assignee": str(RAVI)}))
    assert ravi["completed"] == 1  # only his work in her team


async def test_an_own_records_grant_of_the_permission_reads_only_your_own(act_as):
    own_only = Actor(
        user_id=MEERA, organization_id=TEST_ORG_ID, user_type="employee", name="Meera",
        permissions=frozenset({permissions.TASK_READ, permissions.PERFORMANCE_READ}),
        own_records_only=frozenset({permissions.PERFORMANCE_READ}),
    )
    response = await act_as(own_only).get(f"{BASE}/tasks/performance", params={**PERIOD, "assignee": str(RAVI)})
    assert response.status_code == 403


async def test_bad_periods_and_both_scopes_are_refused(act_as):
    admin = act_as(ADMIN)
    backwards = await admin.get(f"{BASE}/tasks/performance", params={"from": "2026-11-30", "to": "2026-11-01"})
    too_long = await admin.get(f"{BASE}/tasks/performance", params={"from": "2025-01-01", "to": "2026-11-01"})
    both = await admin.get(f"{BASE}/tasks/performance", params={**PERIOD, "assignee": "me", "owning_unit_id": str(TEAM)})
    assert [r.status_code for r in (backwards, too_long, both)] == [422, 422, 422]


# --- Team average ---------------------------------------------------------------


async def test_a_member_gets_their_teams_average_and_nothing_that_names_anyone(act_as, db_session):
    for who, day, due in ((ASHA, 10, 12), (ASHA, 11, 9), (RAVI, 12, 15), (MEERA, 13, 20)):
        await done_task(act_as, db_session, who, at(day), due=at(due), started=at(day, hour=0))

    average = await ok(await act_as(person(DEV)).get(
        f"{BASE}/tasks/performance/team-average", params={**PERIOD, "owning_unit_id": str(TEAM)}
    ))

    assert average["people_counted"] == 3 and average["completed_per_person"] == 1.3
    assert average["on_time_pct"] == 75.0 and average["avg_completion_hours"] == 12.0
    assert average["reason"] is None and average["previous"]["reason"] == "too_few_people"
    assert set(average) == {
        "people_counted", "completed_per_person", "on_time_pct", "on_time_original_pct", "avg_completion_hours",
        "rework_rate_pct", "average_rating", "reason", "unit_id", "date_from", "date_to", "previous",
    }
    assert str(ASHA) not in str(average) and str(RAVI) not in str(average)


async def test_a_team_average_over_too_few_people_is_withheld(act_as, db_session):
    await done_task(act_as, db_session, ASHA, at(10))
    await done_task(act_as, db_session, RAVI, at(11))
    average = await ok(await act_as(person(DEV)).get(
        f"{BASE}/tasks/performance/team-average", params={**PERIOD, "owning_unit_id": str(TEAM)}
    ))
    assert average["reason"] == "too_few_people" and average["people_counted"] == 0
    assert average["completed_per_person"] is None and average["on_time_pct"] is None


async def test_another_teams_average_needs_the_permission(act_as):
    response = await act_as(person(DEV)).get(
        f"{BASE}/tasks/performance/team-average", params={**PERIOD, "owning_unit_id": str(OTHER_TEAM)}
    )
    assert response.status_code == 403 and error_code(response) == "PERMISSION_DENIED"


async def test_team_performance_include_sub_units(act_as, db_session, people):
    dept = people.add_unit("Marketing", code="MKT")
    team_a = people.add_unit("SEO", code="SEO", parent_id=dept)
    other = people.add_unit("Finance", code="FIN")

    await done_task(act_as, db_session, ASHA, at(10), team=dept, due=at(12), started=at(9))
    await done_task(act_as, db_session, RAVI, at(11), team=team_a, due=at(9), started=at(10))
    await done_task(act_as, db_session, MEERA, at(12), team=other, due=at(15), started=at(11))

    exact = await ok(await act_as(ADMIN).get(f"{BASE}/tasks/performance", params={**PERIOD, "owning_unit_id": str(dept)}))
    assert exact["completed"] == 1 and exact["on_time_pct"] == 100.0

    tree = await ok(
        await act_as(ADMIN).get(
            f"{BASE}/tasks/performance",
            params={**PERIOD, "owning_unit_id": str(dept), "include_sub_units": "true"},
        )
    )
    assert tree["completed"] == 2 and tree["on_time_pct"] == 50.0

    # A unit-limited reader sees only the sub-units included in their scope.
    scoped_lead = act_as(
        person(MEERA, permissions.PERFORMANCE_READ, units={permissions.PERFORMANCE_READ: frozenset({dept})})
    )
    limited = await ok(
        await scoped_lead.get(
            f"{BASE}/tasks/performance",
            params={**PERIOD, "owning_unit_id": str(dept), "include_sub_units": "true"},
        )
    )
    assert limited["completed"] == 1


async def test_a_late_review_does_not_make_work_handed_in_on_time_late(act_as, db_session):
    # Due on the 12th, handed in on the 11th, passed on the 15th: on time.
    on_time = await done_task(act_as, db_session, ASHA, at(15), due=at(12), original_due=at(12))
    await history(db_session, on_time, "in_progress", "submitted", at(11))
    await history(db_session, on_time, "submitted", "in_review", at(13))
    await history(db_session, on_time, "in_review", "done", at(15))
    # Due on the 12th, handed in on the 11th, sent back late on the 14th, handed in again on the 16th: late.
    sent_back = await done_task(act_as, db_session, ASHA, at(18), due=at(12), original_due=at(12), review_round=1)
    await history(db_session, sent_back, "in_progress", "submitted", at(11))
    await history(db_session, sent_back, "submitted", "rework", at(14))
    await history(db_session, sent_back, "rework", "submitted", at(16))
    await history(db_session, sent_back, "submitted", "done", at(18))

    mine = await ok(await act_as(person(ASHA)).get(f"{BASE}/tasks/performance", params=PERIOD))

    assert (mine["completed_with_due_date"], mine["on_time"], mine["on_time_pct"]) == (2, 1, 50.0)
    assert (mine["on_time_original"], mine["on_time_original_pct"]) == (1, 50.0)
