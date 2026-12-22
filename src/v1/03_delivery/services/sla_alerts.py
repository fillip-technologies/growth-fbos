"""
Time-limit alerts, for organizations with the `team_alerts` setting on. The worker runs this
every few minutes. For each clock a task's type sets (response: picked up in time; resolution:
finished in time), as the task page shows it:

- at_risk (75 % of the time used): the assignee, or the team's head when nobody has the task;
- breached (100 %): the assignee and the team's head;
- escalated (150 %, still open): the next head above the team's.

The team's head is the nearest head going up from the task's team, skipping units without one.
Each level is told once (models/sla_alert.py). When several levels are reached at once, only the
highest is told. A level reached long before it was seen (the worker was off, or the company
just turned alerts on) is recorded without telling anyone, so nobody gets a flood about old
work. A paused clock, and one already met or closed, alerts nobody.

With the `working_hours` setting the clocks run in working time on the team's calendar, as the
task page shows them. The calendars are read before the check's transaction opens; when an
organization's are unknown right now (identity down, nothing remembered), its tasks wait for the
next run rather than be measured around the clock.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.insert_ignore import insert_ignore
from models.settings import DeliverySettings
from models.sla_alert import SlaAlert
from models.task import Task
from models.workflow_instance import StageRun, WorkflowInstance
from models.workflow_stage import Stage
from services.calendars import OrgCalendars, working_calendars
import services.notifications as notify
from services.task_profiles import AT_RISK_PCT, clock_add, load_profiles, resolution_sla, response_sla, stage_sla

LEVELS = (("at_risk", AT_RISK_PCT), ("breached", 100.0), ("escalated", 150.0))
# A level reached longer ago than this is recorded without telling anyone.
TOO_LATE = timedelta(hours=6)
# Open tasks looked at per run, oldest first.
SCAN_LIMIT = 2000
_CLOCKS = (("response", response_sla), ("resolution", resolution_sla))
_DONE = ("done", "cancelled")


def _in_words(delta: timedelta) -> str:
    minutes = max(1, int(delta.total_seconds() // 60))
    if minutes < 90:
        return f"{minutes} min"
    hours = round(minutes / 60)
    return f"about {hours} h" if hours < 48 else f"about {round(hours / 24)} days"


def stage_kind(run_id: uuid.UUID) -> str:
    """The alert kind of one stage run's clock (fits sla_alerts.kind): a send-back starts a new clock."""
    return "st" + run_id.hex[:18]


async def _timed_stages(session: AsyncSession, task_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple]:
    """The open workflow stage with its own time limit, per task: (run id, stage name, minutes, entered at, paused base)."""
    rows = await session.execute(
        select(WorkflowInstance.subject_id, StageRun.id, Stage.name, Stage.sla_minutes, StageRun.entered_at, StageRun.paused_base)
        .join(StageRun, StageRun.instance_id == WorkflowInstance.id)
        .join(Stage, Stage.id == StageRun.stage_id)
        .where(
            WorkflowInstance.subject_type == "task.task", WorkflowInstance.subject_id.in_(task_ids),
            WorkflowInstance.governs_status.is_(True), StageRun.exited_at.is_(None), Stage.sla_minutes.is_not(None),
        )
    )
    return {row[0]: tuple(row[1:]) for row in rows.all()}


def _tell(session: AsyncSession, task: Task, kind: str, level: str, sla: dict, now: datetime) -> None:
    clock = "picked up" if kind == "response" else "moved on from this stage" if kind.startswith("st") else "finished"
    unit = task.owning_unit_id
    if level == "at_risk":
        title, body = "Time limit close", f"It should be {clock} within {_in_words(sla['due_at'] - now)}."
        if task.assignee_user_id:
            recipients, heads = [task.assignee_user_id], None
        else:
            recipients, heads = [], (unit, 0) if unit else None
    elif level == "breached":
        title, body = "Time limit missed", f"It should have been {clock} {_in_words(now - sla['due_at'])} ago."
        recipients, heads = [task.assignee_user_id], (unit, 0) if unit else None
    else:
        title = "Still overdue"
        body = f"Its time limit ran out {_in_words(now - sla['due_at'])} ago, and it isn't {clock} yet."
        recipients, heads = [], (unit, 1) if unit else None
    notify.sla_alert(session, task, level, title, body, recipients, heads, sla_kind=kind, consumed_pct=sla.get("consumed_pct"))


async def check_time_limits(session_factory: async_sessionmaker[AsyncSession], now: Optional[datetime] = None) -> int:
    """One run over the open tasks of organizations with alerts on. Returns how many alerts were told."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        settings = (
            await session.execute(
                select(DeliverySettings.organization_id, DeliverySettings.working_hours).where(
                    DeliverySettings.team_alerts.is_(True)
                )
            )
        ).all()
    calendars: dict[uuid.UUID, Optional[OrgCalendars]] = {}
    for org_id, counts_working_hours in settings:
        if counts_working_hours:
            calendars[org_id] = await working_calendars.of(org_id)
    with_alerts = [org_id for org_id, _ in settings if not (org_id in calendars and calendars[org_id] is None)]
    if not with_alerts:
        return 0

    async with session_factory() as session:
        fully_escalated = exists().where(
            SlaAlert.task_id == Task.id, SlaAlert.kind == "resolution", SlaAlert.level == "escalated"
        )
        tasks = list(
            (
                await session.execute(
                    select(Task)
                    .where(Task.organization_id.in_(with_alerts), Task.status.notin_(_DONE), ~fully_escalated)
                    .order_by(Task.created_at, Task.id)
                    .limit(SCAN_LIMIT)
                )
            ).scalars().all()
        )
        if not tasks:
            return 0
        profiles = await load_profiles(session, {t.task_type_id for t in tasks})
        recorded = set(
            (
                await session.execute(
                    select(SlaAlert.task_id, SlaAlert.kind, SlaAlert.level).where(SlaAlert.task_id.in_([t.id for t in tasks]))
                )
            ).all()
        )

        timed = await _timed_stages(session, [t.id for t in tasks])
        told = 0
        for task in tasks:
            org_calendars: Optional[OrgCalendars] = calendars.get(task.organization_id)
            calendar = org_calendars.for_unit(task.owning_unit_id) if org_calendars else None
            clocks = [(kind, clock(task, profiles[task.task_type_id], now, calendar)) for kind, clock in _CLOCKS]
            if task.id in timed:
                run_id, _, minutes, entered_at, paused_base = timed[task.id]
                clocks.append((stage_kind(run_id), stage_sla(task, minutes, entered_at, paused_base, now, calendar)))
            for kind, sla in clocks:
                if sla is None or sla["state"] not in ("at_risk", "breached"):
                    continue
                reached = [
                    (level, pct) for level, pct in LEVELS
                    if sla["consumed_pct"] >= pct and (task.id, kind, level) not in recorded
                ]
                if not reached:
                    continue
                highest = reached[-1][0]
                for level, pct in reached:
                    started = sla.get("started_at", task.created_at)
                    reached_at = clock_add(started, sla["target_minutes"] * pct / 100 + sla["paused_minutes"], calendar)
                    tell = level == highest and now - reached_at <= TOO_LATE
                    inserted = await session.execute(
                        insert_ignore(SlaAlert).values(task_id=task.id, kind=kind, level=level, notified=tell, created_at=now)
                    )
                    # Another run recorded it first: it was told (or not) there.
                    if inserted.rowcount == 1 and tell:
                        _tell(session, task, kind, level, sla, now)
                        told += 1
        await session.commit()
    return told
