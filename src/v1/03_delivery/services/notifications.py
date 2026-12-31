"""
What people are told about delivery's work. Each notification is an outbox row (models/outbox.py)
added to the same session as the change, so it is saved with it (or not at all); the worker
sends it to the communication service later. Nobody is told about their own action.

- assigned: the assignee, when someone gives them a task or the team's policy does;
- review_requested: the named reviewer, when the work is submitted;
- sent_back: the assignee, when a review sends the work back, with the feedback;
- done / cancelled: the task's watchers (whoever asked for it), and for a cancelled task its assignee;
- commented: everyone on the task (assignee, reviewer, requester, watchers) and whoever commented before.

With the organization's `team_alerts` setting (the callers check it):
- request_for_team / handover_for_team: the head of the team the work went to;
- sla_alert: a time limit close or missed (services/sla_alerts.py).

A team's head isn't known here (identity is): the row names the unit, and the worker asks
identity whom to tell when it sends it (`unit_heads`: the unit, and how many heads up the chain
to skip). So saving never waits on identity.

Who hears about each event is the organization's choice (communication's notification settings).
A row therefore carries everyone it can name *by role* (`recipients_by_role`: assignee, reviewer,
requester, watchers, and unit_head once the worker has asked identity), and communication keeps the
roles the organization's setting lists. The defaults are what people were told before the settings
existed. `data` holds the values a message template can use ({{task_code}}, {{task_title}}, ...).

Four more events exist for organizations that want them and are off until an admin turns them on:
created, status_changed, started, blocked (`record_status_change` sends the last three; every
status change in services/tasks.py passes there).
"""
from collections.abc import Iterable, Mapping
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.outbox import OutboxEvent
from models.task import Task, TaskWatcher
from models.task_tracking import TaskComment

TASK_SUBJECT = "task.task"
_TITLE_MAX, _BODY_MAX = 255, 2000
_COMMENT_MAX = 300  # a comment's start; the task shows the rest


Roles = Mapping[str, Iterable[Optional[uuid.UUID]]]


def _add(
    session: AsyncSession,
    organization_id: uuid.UUID,
    event_type: str,
    *,
    title: str,
    subject: dict,
    action_url: str,
    roles: Optional[Roles] = None,
    by_user_id: Optional[uuid.UUID] = None,
    body: str = "",
    urgency: str = "normal",
    unit_heads: Optional[tuple[uuid.UUID, int]] = None,
    data: Optional[Mapping[str, object]] = None,
) -> None:
    named = {
        role: sorted({str(user_id) for user_id in users if user_id and user_id != by_user_id})
        for role, users in (roles or {}).items()
    }
    named = {role: ids for role, ids in named.items() if ids}
    if not named and unit_heads is None:
        return
    payload = {
        "recipient_user_ids": [],  # always-send: none; who hears is decided by role
        "recipients_by_role": named,
        "title": title[:_TITLE_MAX],
        "body": body[:_BODY_MAX],
        "action_url": action_url,
        "subject": subject,
        "urgency": urgency,
        "actor_user_id": str(by_user_id) if by_user_id else None,
        "data": {key: value for key, value in (data or {}).items() if value is not None},
    }
    if unit_heads is not None:
        unit_id, skip = unit_heads
        payload["unit_heads"] = {"unit_id": str(unit_id), "skip": skip}
        payload["exclude_user_ids"] = [str(by_user_id)] if by_user_id else []
    session.add(OutboxEvent(organization_id=organization_id, event_type=event_type, payload=payload))


def _task_roles(task: Task, watchers: Iterable[uuid.UUID] = ()) -> dict[str, list[Optional[uuid.UUID]]]:
    """Everyone the task itself names, by role. `watchers` only where the caller has them (a query)."""
    return {
        "assignee": [task.assignee_user_id],
        "reviewer": [task.reviewer_user_id],
        "requester": [task.created_by],
        "watchers": list(watchers),
    }


def _task_data(task: Task, **extra: object) -> dict[str, object]:
    return {
        "task_code": task.code,
        "task_title": task.title,
        "task_link": f"/tasks/{task.id}",
        "due_date": task.due_at.date().isoformat() if task.due_at else None,
        **extra,
    }


def _about_task(
    session: AsyncSession,
    task: Task,
    event: str,
    title: str,
    *,
    roles: Optional[Roles] = None,
    by_user_id: Optional[uuid.UUID] = None,
    body: str = "",
    urgency: Optional[str] = None,
    unit_heads: Optional[tuple[uuid.UUID, int]] = None,
    data: Optional[Mapping[str, object]] = None,
) -> None:
    _add(
        session,
        task.organization_id,
        f"delivery.task.{event}.v1",
        title=f"{title}: {task.code} {task.title}",
        subject={"type": TASK_SUBJECT, "id": str(task.id)},
        action_url=f"/tasks/{task.id}",
        roles=roles,
        by_user_id=by_user_id,
        body=body,
        urgency=urgency or ("high" if task.priority == "p1" else "normal"),
        unit_heads=unit_heads,
        data={**_task_data(task), **(data or {})},
    )


async def _watchers(session: AsyncSession, task: Task) -> list[uuid.UUID]:
    rows = await session.execute(select(TaskWatcher.user_id).where(TaskWatcher.task_id == task.id))
    return list(rows.scalars().all())


def assigned(session: AsyncSession, task: Task, by_user_id: Optional[uuid.UUID]) -> None:
    """`by_user_id` None: the team's assignment policy gave it out."""
    body = "Given to you by your team's rule for new work." if by_user_id is None else ""
    _about_task(session, task, "assigned", "Assigned to you", roles=_task_roles(task), by_user_id=by_user_id, body=body)


def review_requested(session: AsyncSession, task: Task, by_user_id: uuid.UUID) -> None:
    _about_task(session, task, "review_requested", "Ready for your review", roles=_task_roles(task), by_user_id=by_user_id)


def sent_back(session: AsyncSession, task: Task, by_user_id: uuid.UUID, feedback: str) -> None:
    _about_task(
        session, task, "sent_back", "Sent back for changes", roles=_task_roles(task), by_user_id=by_user_id, body=feedback,
        data={"feedback": feedback},
    )


async def done(session: AsyncSession, task: Task, by_user_id: uuid.UUID) -> None:
    roles = _task_roles(task, await _watchers(session, task))
    _about_task(session, task, "done", "Done", roles=roles, by_user_id=by_user_id)


async def cancelled(session: AsyncSession, task: Task, by_user_id: uuid.UUID, reason: str) -> None:
    roles = _task_roles(task, await _watchers(session, task))
    _about_task(session, task, "cancelled", "Cancelled", roles=roles, by_user_id=by_user_id, body=reason, data={"reason": reason})


async def held(session: AsyncSession, task: Task, by_user_id: uuid.UUID, reason: str) -> None:
    roles = _task_roles(task, await _watchers(session, task))
    _about_task(session, task, "held", "Put on hold", roles=roles, by_user_id=by_user_id, body=reason, data={"reason": reason})


async def resumed(session: AsyncSession, task: Task, by_user_id: uuid.UUID) -> None:
    roles = _task_roles(task, await _watchers(session, task))
    _about_task(session, task, "resumed", "Back in play", roles=roles, by_user_id=by_user_id)


async def commented(session: AsyncSession, task: Task, by_user_id: uuid.UUID, comment: str) -> None:
    """Whoever commented before follows the conversation, so they are told as watchers are."""
    earlier = await session.execute(
        select(TaskComment.author_id).where(TaskComment.task_id == task.id, TaskComment.deleted_at.is_(None)).distinct()
    )
    followers = [*await _watchers(session, task), *earlier.scalars().all()]
    start = comment if len(comment) <= _COMMENT_MAX else f"{comment[:_COMMENT_MAX - 1].rstrip()}…"
    _about_task(
        session, task, "commented", "New comment", roles=_task_roles(task, followers), by_user_id=by_user_id, body=start,
        data={"comment": start},
    )


# --- Events organizations can switch on (off until an admin does) ---------------------


async def created(session: AsyncSession, task: Task, by_user_id: Optional[uuid.UUID]) -> None:
    roles = _task_roles(task, await _watchers(session, task))
    _about_task(session, task, "created", "New task", roles=roles, by_user_id=by_user_id)


async def record_status_change(
    session: AsyncSession,
    task: Task,
    from_status: Optional[str],
    to_status: str,
    by_user_id: Optional[uuid.UUID],
    reason: Optional[str] = None,
) -> None:
    """
    One status change: `status_changed` always, and `started` / `blocked` for those two statuses.
    Every one of these is off until an organization switches it on, so a change that happens often
    costs one small row here and a skipped record there.
    """
    if from_status is None or from_status == to_status:
        return  # a new task is "created", not a status change
    roles = _task_roles(task, await _watchers(session, task))
    extra = {"from_status": from_status, "to_status": to_status, "reason": reason}
    _about_task(
        session, task, "status_changed", "Status changed", roles=roles, by_user_id=by_user_id, body=reason or "",
        data=extra,
    )
    if to_status == "in_progress":
        _about_task(session, task, "started", "Started", roles=roles, by_user_id=by_user_id, data=extra)
    elif to_status == "blocked":
        _about_task(
            session, task, "blocked", "Blocked", roles=roles, by_user_id=by_user_id, body=reason or "", data=extra
        )


# --- For team heads (the `team_alerts` setting) -----------------------------------


def request_for_team(session: AsyncSession, task: Task, by_user_id: uuid.UUID) -> None:
    """A request waiting unassigned in the team's queue: its head hears about it."""
    if task.owning_unit_id is None:
        return
    _about_task(
        session, task, "requested", "New request for your team", by_user_id=by_user_id,
        body="It waits in your team's queue until someone takes it.", unit_heads=(task.owning_unit_id, 0),
    )


def unassigned_place_holder(session: AsyncSession, task: Task, by_user_id: Optional[uuid.UUID] = None) -> None:
    """A task assigned by role/place had no current holder: left in team queue and the head is told."""
    if task.owning_unit_id is None:
        return
    _about_task(
        session,
        task,
        "unassigned_place",
        "Role vacant: task left in team queue",
        by_user_id=by_user_id,
        body="Nobody currently holds the role selected for this task, so it waits in your team's queue.",
        unit_heads=(task.owning_unit_id, 0),
    )


def handover_for_team(
    session: AsyncSession,
    organization_id: uuid.UUID,
    to_unit_id: uuid.UUID,
    subject: dict,
    label: str,
    reason: str,
    by_user_id: uuid.UUID,
) -> None:
    """Work handed over to a team waits for it to accept or reject: its head hears about it."""
    _add(
        session,
        organization_id,
        "delivery.handover.requested.v1",
        title=f"Handover for your team: {label}",
        subject=subject,
        action_url="/tasks?view=handovers",
        by_user_id=by_user_id,
        body=reason,
        unit_heads=(to_unit_id, 0),
        data={"subject_label": label, "reason": reason, "link": "/tasks?view=handovers"},
    )


def sla_alert(
    session: AsyncSession,
    task: Task,
    level: str,
    title: str,
    body: str,
    recipients: Iterable[Optional[uuid.UUID]],
    unit_heads: Optional[tuple[uuid.UUID, int]],
    sla_kind: Optional[str] = None,
    consumed_pct: Optional[float] = None,
) -> None:
    """`recipients`: the people the time limit concerns (the assignee), sent as the `assignee` role."""
    recipients = list(recipients)
    if not any(recipients) and unit_heads is None:
        return  # nobody to tell: no row at all
    roles = {"assignee": list(recipients), "reviewer": [task.reviewer_user_id], "requester": [task.created_by]}
    _about_task(
        session, task, f"sla_{level}", title, roles=roles, body=body,
        urgency="high" if level == "at_risk" else "urgent", unit_heads=unit_heads,
        data={"sla_kind": sla_kind, "consumed_pct": consumed_pct},
    )
