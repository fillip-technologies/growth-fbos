"""
The activity feed (GET /tasks/activity): who did what on which task, newest first, read from
the records tasks already keep:
- created: the task itself (`created_by`);
- assigned: the assignment history (`task_assignments`, the assignee role);
- status changes: the status history (`task_status_history`), named for what they mean
  (started, submitted, completed, sent_back, cancelled, else status_changed). A failed review
  and a workflow sending work back are status changes too, with the feedback as the note;
  moves into "assigned" are left out, the assignment says it;
- commented: comments not deleted, the note being the comment's start.

Only events on tasks the caller may see (the task list's own filter) are listed; another
person's or a team's feed also needs delivery.performance.read (services/performance.py).

Each source is read newest first up to the page size and the pages merged; the cursor is the
last event's (time, source, id), so pages never skip or repeat an event.
"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from models.task import Task
from models.task_assignment import TaskAssignment
from models.task_tracking import TaskComment, TaskStatusHistory
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.task_activity import ActivityItem, ActivityTaskRef
from services.identity_client import Actor
from services.performance import performance_scope
from services.refs import user_ref
from services.tasks import TaskFilters, _filtered_tasks

NOTE_LENGTH = 140
REVIEW_STATUSES = ("submitted", "in_review")
BACK_TO_WORK = ("rework", "open", "assigned", "in_progress")


def _naive_utc(moment: datetime) -> datetime:
    """Stored without a zone (UTC): compare like with like whatever the driver returned."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


@dataclass(frozen=True)
class Cursor:
    at: datetime
    source: str
    id: str


def _decode(cursor: Optional[str]) -> Optional[Cursor]:
    if not cursor:
        return None
    data = decode_cursor(cursor)
    try:
        return Cursor(at=datetime.fromisoformat(data["at"]), source=str(data["source"]), id=str(data["id"]))
    except (KeyError, TypeError, ValueError):
        raise ValidationFailedError("cursor", "Unknown cursor: start again from the first page") from None


def _after(cursor: Optional[Cursor], source: str, at_column, id_column):
    """Events of `source` that come after the cursor in (time, source, id), newest first."""
    if cursor is None:
        return None
    if source < cursor.source:
        return at_column <= cursor.at
    if source > cursor.source:
        return at_column < cursor.at
    return or_(at_column < cursor.at, and_(at_column == cursor.at, id_column < cursor.id))


def status_kind(from_status: Optional[str], to_status: str) -> str:
    if from_status in REVIEW_STATUSES and to_status in BACK_TO_WORK:
        return "sent_back"
    if from_status == "done" and to_status == "rework":
        return "sent_back"
    return {
        "in_progress": "started",
        "submitted": "submitted",
        "in_review": "submitted",
        "done": "completed",
        "cancelled": "cancelled",
    }.get(to_status, "status_changed")


def _short(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    text = text.strip()
    return text if len(text) <= NOTE_LENGTH else text[: NOTE_LENGTH - 1].rstrip() + "…"


async def _rows(session: AsyncSession, query, at_column, id_column, source: str, cursor: Optional[Cursor], limit: int):
    after = _after(cursor, source, at_column, id_column)
    if after is not None:
        query = query.where(after)
    return (await session.execute(query.order_by(at_column.desc(), id_column.desc()).limit(limit))).all()


async def activity(
    session: AsyncSession,
    actor: Actor,
    filters: TaskFilters,
    assignee: Optional[str],
    owning_unit_id: Optional[uuid.UUID],
    actor_user_id: Optional[uuid.UUID],
    limit: int,
    cursor: Optional[str],
) -> PageResponse[ActivityItem]:
    org_id = actor.organization_id
    after = _decode(cursor)
    if assignee is not None or owning_unit_id is not None:
        # Asking for someone's or a team's activity needs what their figures need.
        performance_scope(actor, assignee, owning_unit_id)
    if actor_user_id is not None and actor_user_id != actor.user_id:
        performance_scope(actor, str(actor_user_id), None)

    visible = _filtered_tasks(org_id, actor.user_id, filters).with_only_columns(Task.id)
    if owning_unit_id is not None:
        visible = visible.where(Task.owning_unit_id == owning_unit_id)
    if assignee is not None:
        credited = func.coalesce(Task.completed_by_assignee_id, Task.assignee_user_id)
        visible = visible.where(credited == (actor.user_id if assignee == "me" else uuid.UUID(assignee)))
    task_columns = (Task.id, Task.code, Task.title)

    def by(column):
        return [column == actor_user_id] if actor_user_id is not None else []

    events: list[tuple[datetime, str, str, dict[str, Any]]] = []

    created = await _rows(
        session,
        select(Task.created_at, Task.created_by, *task_columns).where(Task.id.in_(visible), *by(Task.created_by)),
        Task.created_at, Task.id, "a_created", after, limit + 1,
    )
    for at, who, task_id, code, title in created:
        events.append((at, "a_created", str(task_id), dict(kind="created", actor=who, task=(task_id, code, title))))

    assigned = await _rows(
        session,
        select(TaskAssignment.id, TaskAssignment.assigned_at, TaskAssignment.assigned_by, TaskAssignment.user_id, *task_columns)
        .join(Task, Task.id == TaskAssignment.task_id)
        .where(
            Task.id.in_(visible), TaskAssignment.assignment_role == "assignee", TaskAssignment.user_id.is_not(None),
            *by(TaskAssignment.assigned_by),
        ),
        TaskAssignment.assigned_at, TaskAssignment.id, "b_assigned", after, limit + 1,
    )
    for event_id, at, who, given_to, task_id, code, title in assigned:
        events.append((at, "b_assigned", str(event_id), dict(kind="assigned", actor=who, assignee=given_to, task=(task_id, code, title))))

    changes = await _rows(
        session,
        select(
            TaskStatusHistory.id, TaskStatusHistory.changed_at, TaskStatusHistory.changed_by,
            TaskStatusHistory.from_status, TaskStatusHistory.to_status, TaskStatusHistory.reason, *task_columns,
        )
        .join(Task, Task.id == TaskStatusHistory.task_id)
        .where(
            Task.id.in_(visible),
            TaskStatusHistory.from_status.is_not(None),  # the first status is the task being created
            TaskStatusHistory.to_status != "assigned",  # the assignment says it
            TaskStatusHistory.from_status != TaskStatusHistory.to_status,  # no change of status (an item added, A20)
            *by(TaskStatusHistory.changed_by),
        ),
        TaskStatusHistory.changed_at, TaskStatusHistory.id, "c_status", after, limit + 1,
    )
    for event_id, at, who, from_status, to_status, reason, task_id, code, title in changes:
        events.append((at, "c_status", str(event_id), dict(
            kind=status_kind(from_status, to_status), actor=who, from_status=from_status, to_status=to_status,
            note=_short(reason), task=(task_id, code, title),
        )))

    comments = await _rows(
        session,
        select(TaskComment.id, TaskComment.created_at, TaskComment.author_id, TaskComment.body, *task_columns)
        .join(Task, Task.id == TaskComment.task_id)
        .where(Task.id.in_(visible), TaskComment.deleted_at.is_(None), *by(TaskComment.author_id)),
        TaskComment.created_at, TaskComment.id, "d_comment", after, limit + 1,
    )
    for event_id, at, who, body, task_id, code, title in comments:
        events.append((at, "d_comment", str(event_id), dict(kind="commented", actor=who, note=_short(body), task=(task_id, code, title))))

    # Newest first; ties in time by source, then id, the order each query's cursor condition follows.
    events.sort(key=lambda event: (_naive_utc(event[0]), event[1], event[2]), reverse=True)
    page, has_more = events[:limit], len(events) > limit
    next_cursor = None
    if has_more and page:
        at, source, event_id, _ = page[-1]
        next_cursor = encode_cursor({"at": _naive_utc(at).isoformat(), "source": source, "id": event_id})
    return PageResponse[ActivityItem](
        data=[_item(at, source, event_id, fields) for at, source, event_id, fields in page],
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )


def _item(at: datetime, source: str, event_id: str, fields: dict[str, Any]) -> ActivityItem:
    task_id, code, title = fields.pop("task")
    return ActivityItem(
        id=f"{source[2:]}:{event_id}",
        at=at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at,
        kind=fields.pop("kind"),
        actor=user_ref(fields.pop("actor")),
        assignee=user_ref(fields.pop("assignee", None)),
        task=ActivityTaskRef(id=task_id, code=code, title=title),
        **fields,
    )
