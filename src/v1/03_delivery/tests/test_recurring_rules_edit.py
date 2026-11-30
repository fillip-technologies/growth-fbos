"""
B9: a recurring rule can be paused, resumed, ended and changed (If-Match), never racing the
worker; it can name who does and who checks each task, when it is due and its labels; and titles
can say the month (`{month_name} {year}`).
"""
from datetime import date, datetime, timedelta, timezone
import uuid

import pytest

import services.recurring as recurring
from models.task_template import RecurringTaskRule
from services.tasks import recurring_title
from tests.test_own_records import error_code
from tests.test_recurring import MON_5, MON_12, made, make_rule, moment, sessions, stored_rule, utc  # noqa: F401
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio


async def patch(client, rule: dict, expect: int = 200, version=None, **body):
    headers = {"If-Match": f'"{version if version is not None else rule["version"]}"'}
    response = await client.patch(f"{BASE}/recurring-task-rules/{rule['id']}", json=body, headers=headers)
    return await ok(response, expect) if expect < 400 else response


# --- What each task gets -----------------------------------------------------------------


async def test_a_rule_names_who_does_and_checks_each_task_its_due_date_and_labels(async_client, db_session, sessions, people):
    doer, checker = people.add("Asha"), people.add("Ravi")
    rule = await make_rule(
        async_client, db_session,
        assignee_user_id=str(doer.id), reviewer_user_id=str(checker.id), due_in_days=3, labels=["smm", "monthly"],
    )
    assert (rule["assignee"]["name"], rule["reviewer"]["name"], rule["due_in_days"], rule["labels"]) == (
        "Asha", "Ravi", 3, ["smm", "monthly"]
    )
    assert rule["version"] == 1

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    [task] = await made(sessions)
    assert (task.assignee_user_id, task.reviewer_user_id, task.status) == (doer.id, checker.id, "assigned")
    assert moment(task.due_at.isoformat()) == MON_5 + timedelta(days=3)
    assert task.attributes["labels"] == ["smm", "monthly"]


async def test_a_reviewer_who_left_is_dropped_from_new_tasks(async_client, db_session, sessions, people):
    checker = people.add("Ravi")
    await make_rule(async_client, db_session, reviewer_user_id=str(checker.id))
    people.everyone.remove(checker)
    await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0))
    [task] = await made(sessions)
    assert task.reviewer_user_id is None


async def test_the_reviewer_must_be_someone_else_and_in_the_company(async_client, db_session, people):
    doer = people.add("Asha")
    same = await make_rule(async_client, db_session, status=422, assignee_user_id=str(doer.id), reviewer_user_id=str(doer.id))
    assert error_code(same) == "REVIEWER_NOT_ALLOWED"
    stranger = await make_rule(async_client, db_session, status=422, reviewer_user_id=str(uuid.uuid4()))
    assert error_code(stranger) == "REVIEWER_NOT_ALLOWED"


async def test_titles_can_say_the_month():
    day = date(2026, 12, 1)
    assert recurring_title("SMM · {month_name} {year}", day) == "SMM · December 2026"
    assert recurring_title("Report {year}-{month}", day) == "Report 2026-12"
    assert recurring_title("Report for {date}", day) == "Report for 2026-12-01"
    assert recurring_title("Weekly report", day) == "Weekly report · 2026-12-01"  # as before


# --- Pause, resume, end -----------------------------------------------------------------


async def test_a_paused_rule_makes_nothing_and_resuming_skips_what_was_missed(async_client, db_session, sessions, people):
    rule = await make_rule(async_client, db_session)
    paused = await patch(async_client, rule, status="paused")
    assert (paused["status"], paused["version"]) == ("paused", 2)
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 0

    resumed = await patch(async_client, paused, status="active")
    assert resumed["status"] == "active"
    # The Mondays missed while paused are not made: the next one is after now.
    assert moment(resumed["next_run_at"]) > datetime.now(timezone.utc)
    assert await made(sessions) == []


async def test_an_ended_rule_stays_ended(async_client, db_session, sessions, people):
    rule = await make_rule(async_client, db_session)
    ended = await patch(async_client, rule, status="ended")
    assert ended["status"] == "ended"
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 0
    again = await patch(async_client, ended, 409, status="active")
    assert error_code(again) == "INVALID_STATE_TRANSITION"


async def test_edits_need_the_current_version(async_client, db_session):
    rule = await make_rule(async_client, db_session)
    missing = await async_client.patch(f"{BASE}/recurring-task-rules/{rule['id']}", json={"status": "paused"})
    assert missing.status_code == 428
    stale = await patch(async_client, rule, 412, version=7, status="paused")
    assert error_code(stale) == "VERSION_CONFLICT"
    unknown = await async_client.patch(
        f"{BASE}/recurring-task-rules/{uuid.uuid4()}", json={"status": "paused"}, headers={"If-Match": '"1"'}
    )
    assert unknown.status_code == 404


# --- Changing it --------------------------------------------------------------------------


async def test_a_new_schedule_starts_from_now(async_client, db_session):
    rule = await make_rule(async_client, db_session)
    changed = await patch(async_client, rule, rrule="FREQ=MONTHLY;BYMONTHDAY=1;BYHOUR=9;BYMINUTE=0;BYSECOND=0")
    assert changed["rrule"].startswith("FREQ=MONTHLY")
    assert moment(changed["next_run_at"]) > datetime.now(timezone.utc)
    bad = await patch(async_client, changed, 422, rrule="FREQ=SOMETIMES")
    assert error_code(bad) == "RRULE_INVALID"


async def test_people_due_date_and_labels_can_change_or_be_cleared(async_client, db_session, people):
    doer = people.add("Asha")
    rule = await make_rule(async_client, db_session, due_in_days=2, labels=["a"])
    changed = await patch(async_client, rule, assignee_user_id=str(doer.id), due_in_days=None, labels=["b", "c"])
    assert (changed["assignee"]["name"], changed["due_in_days"], changed["labels"]) == ("Asha", None, ["b", "c"])
    refused = await patch(async_client, changed, 422, reviewer_user_id=str(doer.id))
    assert error_code(refused) == "REVIEWER_NOT_ALLOWED"
    no_team = await patch(async_client, changed, 422, owning_unit_id=None)
    assert no_team.status_code == 422


async def test_an_end_date_before_the_next_task_is_refused(async_client, db_session):
    rule = await make_rule(async_client, db_session)
    refused = await patch(async_client, rule, 422, ends_at="2026-10-02T00:00:00Z")
    assert error_code(refused) == "RRULE_INVALID"


# --- Never racing the worker ---------------------------------------------------------------


async def test_a_pause_landing_while_the_worker_runs_makes_no_task(async_client, db_session, sessions, people):
    rule = await make_rule(async_client, db_session)
    async with sessions() as worker_session:
        read_by_worker = await worker_session.get(RecurringTaskRule, uuid.UUID(rule["id"]))  # the worker has read it...
        await patch(async_client, rule, status="paused")  # ...then someone pauses it
        assert not await recurring._run_rule(worker_session, people, read_by_worker, utc(2026, 10, 5, 4, 0))
        await worker_session.commit()
    assert await made(sessions) == []
    assert (await stored_rule(sessions, rule["id"])).status == "paused"


async def test_a_rule_the_worker_moved_on_can_still_be_edited(async_client, db_session, sessions, people):
    rule = await make_rule(async_client, db_session)
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    # The worker moves next_run_at but not the version: the edit reads the rule fresh and applies.
    stored = await stored_rule(sessions, rule["id"])
    assert moment(stored.next_run_at.isoformat()) == MON_12
    current = (await ok(await async_client.get(f"{BASE}/recurring-task-rules")))["data"][0]
    assert moment(current["next_run_at"]) == MON_12
    assert (await patch(async_client, current, status="paused"))["status"] == "paused"
