"""
B13: a workflow stage's own time limit (`sla_minutes`). Its clock starts when the task enters the
stage, pauses only for what comes after, starts again after a send-back, shows on the task, and
is alerted like the task's own time limits. Plus what the builder offers.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from models.sla_alert import SlaAlert
from models.workflow_instance import StageRun
from services.sla_alerts import check_time_limits
from tests.test_own_records import ADMIN, act_as  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import link, publish, step
from tests.test_team_alerts import alerts_on, alerts_told, sessions  # noqa: F401 — sessions is a fixture
from tests.test_smoke import BASE, create_task, ok

pytestmark = pytest.mark.asyncio

WRITER = uuid.uuid4()
STAGES = [
    {"code": "brief", "name": "Brief", "seq": 1, "stage_type": "start", "status_category": "open"},
    {"code": "writing", "name": "Writing", "seq": 2, "stage_type": "normal", "status_category": "in_progress", "sla_minutes": 60},
    {"code": "review", "name": "Review", "seq": 3, "stage_type": "normal", "status_category": "in_review"},
    {"code": "done", "name": "Done", "seq": 4, "stage_type": "end", "status_category": "done"},
]
TRANSITIONS = [
    {"code": "write", "name": "Write", "from": "brief", "to": "writing", "trigger_type": "manual"},
    {"code": "hand_in", "name": "Hand in", "from": "writing", "to": "review", "trigger_type": "manual"},
    {"code": "send_back", "name": "Send back", "from": "review", "to": "writing", "trigger_type": "manual"},
    {"code": "approve", "name": "Approve", "from": "review", "to": "done", "trigger_type": "manual"},
]


async def writing(act_as) -> dict:
    admin = act_as(ADMIN)
    await publish(admin, "copy-flow", stages=STAGES, transitions=TRANSITIONS)
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "copy", "name": "Copy"}), 201)
    await link(admin, kind, "copy-flow")
    task = await create_task(admin, task_type_code="copy", owning_unit_id=str(uuid.uuid4()), assignee_user_id=str(WRITER))
    return await step(admin, task, "write")


async def entered_at(sessions, task: dict) -> datetime:
    async with sessions() as session:
        run = await session.scalar(
            select(StageRun).where(StageRun.instance_id == uuid.UUID(task["governing_workflow"]["instance_id"]), StageRun.exited_at.is_(None))
        )
        moment = run.entered_at
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


async def test_the_stage_clock_shows_on_the_task(act_as, sessions):
    task = await writing(act_as)
    sla = task["governing_workflow"]["stage"]["sla"]
    assert (sla["kind"], sla["state"], sla["target_minutes"], sla["paused_minutes"]) == ("stage", "running", 60, 0)
    started = await entered_at(sessions, task)
    due = datetime.fromisoformat(sla["due_at"])
    due = due.replace(tzinfo=timezone.utc) if due.tzinfo is None else due
    assert abs((due - started) - timedelta(minutes=60)) < timedelta(seconds=2)
    # A stage without a limit has no clock.
    task = await step(act_as(ADMIN), task, "hand_in")
    assert task["governing_workflow"]["stage"]["sla"] is None


async def test_a_stage_clock_is_alerted_and_starts_again_after_a_send_back(act_as, sessions):
    task = await writing(act_as)
    await alerts_on(act_as(ADMIN))
    started = await entered_at(sessions, task)
    assert await check_time_limits(sessions, now=started + timedelta(minutes=30)) == 0
    assert await check_time_limits(sessions, now=started + timedelta(minutes=50)) == 1  # at risk
    assert await check_time_limits(sessions, now=started + timedelta(minutes=61)) == 1  # missed
    assert [level for level, *_ in await alerts_told(sessions)] == ["at_risk", "breached"]

    admin = act_as(ADMIN)
    task = await step(admin, await step(admin, task, "hand_in"), "send_back")
    again = await entered_at(sessions, task)
    # The new round has its own clock: it alerts again when it runs low.
    assert await check_time_limits(sessions, now=again + timedelta(minutes=50)) == 1
    async with sessions() as session:
        kinds = set((await session.execute(select(SlaAlert.kind).where(SlaAlert.task_id == uuid.UUID(task["id"])))).scalars())
    assert len({k for k in kinds if k.startswith("st")}) == 2


async def test_builder_options(act_as):
    options = await ok(await act_as(ADMIN).get(f"{BASE}/workflow/builder-options"))
    assert "delivery.task.review" in options["permissions"]
    assert all(code.startswith("delivery.") for code in options["permissions"])
    assert "context_patch" in options["condition_context"]
    assert "sla_minutes" in options["sla"]


async def test_the_stage_limit_round_trips_in_the_version(act_as):
    admin = act_as(ADMIN)
    await publish(admin, "copy-flow", stages=STAGES, transitions=TRANSITIONS)
    version = await ok(await admin.get(f"{BASE}/workflow/definitions/copy-flow/versions/1"))
    assert {s["code"]: s["sla_minutes"] for s in version["content"]["stages"]}["writing"] == 60


def test_only_pauses_after_entering_the_stage_count():
    from models.task import Task
    from services.task_profiles import stage_sla

    entered = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
    task = Task(status="in_progress", attributes={"sla_paused_minutes": 45})  # 30 before the stage, 15 in it
    clock = stage_sla(task, 60, entered, 30, entered + timedelta(minutes=45))
    assert (clock["paused_minutes"], clock["consumed_pct"], clock["state"]) == (15, 50.0, "running")
    assert clock["due_at"] == entered + timedelta(minutes=75)
    blocked = Task(status="blocked", attributes={"sla_paused_minutes": 30, "sla_paused_since": entered.isoformat()})
    assert stage_sla(blocked, 60, entered, 30, entered + timedelta(minutes=10))["state"] == "paused"
    assert stage_sla(Task(status="done", attributes={}), 60, entered, 0, entered) is None
