"""
A review is a task of the reviewer's (2026-12-11). When a task goes for review, its named reviewer
gets a linked task "Review: <title>" (`attributes.automatic_event` = `delivery.task.review`, subject
the task it checks), so their reviews show in their task list, My work, the person report and the
team's figures like any other work.

- Made when the task enters review (submitted / in review) and has a named checker: the task's
  reviewer, else the named person of its workflow's review stage. A stage checked by a pool of
  people (a unit or a permission) gets none: nobody to give it to.
- One open review task per task. Each round of review is its own task: a send-back closes it
  (outcome `sent_back`), and the next hand-in makes the next one.
- Closed by the review itself, never by hand: passed (`passed`) or sent back (`sent_back`), and
  credited to whoever actually reviewed it. Cancelled with no review when the task it checks is
  cancelled or handed over to another team while in review.
- A company switches it off with the automatic task `delivery.task.review` (on by default).

This module never imports services.tasks (which calls it): tasks.py passes in what it knows.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.task import Task
from models.task_assignment import TaskAssignment
from models.task_template import TaskType
from models.task_tracking import TaskReview, TaskStatusHistory
from models.workflow_instance import StageRun, WorkflowInstance
from models.workflow_stage import Stage, Transition
from services.automatic_tasks import get_event_override
from services.codes import next_task_code
from services.settings import automatic_tasks_raw
from services.stage_checker import REVIEW_CATEGORY, is_send_back_transition

REVIEW_EVENT = "delivery.task.review"
REVIEW_SUBJECT = "delivery.task"
WORKFLOW_TASK_SUBJECT = "task.task"  # how a workflow names the task it governs
REVIEW_STATUSES = frozenset({"submitted", "in_review"})
_CLOSED = ("done", "cancelled")
_TYPE_CODES = ("review", "task", "general")


def is_review_task(task: Task) -> bool:
    return (task.attributes or {}).get("automatic_event") == REVIEW_EVENT


def _key_prefix(task_id: uuid.UUID) -> str:
    return f"{REVIEW_EVENT}:{task_id}:"


async def _review_tasks_of(session: AsyncSession, task: Task) -> list[Task]:
    rows = await session.execute(
        select(Task)
        .where(Task.organization_id == task.organization_id, Task.link_key.like(f"{_key_prefix(task.id)}%"))
        .order_by(Task.created_at)
    )
    return list(rows.scalars().all())


async def open_review_task(session: AsyncSession, task: Task) -> Optional[Task]:
    for row in await _review_tasks_of(session, task):
        if row.status not in _CLOSED:
            return row
    return None


async def _review_type(session: AsyncSession, org_id: uuid.UUID) -> Optional[TaskType]:
    rows = (
        await session.execute(
            select(TaskType).where(
                or_(TaskType.organization_id == org_id, TaskType.organization_id.is_(None)),
                TaskType.code.in_(_TYPE_CODES),
            )
        )
    ).scalars().all()
    by_code: dict[str, TaskType] = {}
    for row in rows:
        if row.code not in by_code or row.organization_id == org_id:
            by_code[row.code] = row
    return next((by_code[code] for code in _TYPE_CODES if code in by_code), None)


def _assign(session: AsyncSession, review: Task, user_id: uuid.UUID, by: Optional[uuid.UUID]) -> None:
    session.add(
        TaskAssignment(
            task_id=review.id, unit_id=review.owning_unit_id, user_id=user_id, assignment_role="assignee", assigned_by=by
        )
    )


async def _end_assignment(session: AsyncSession, review: Task, at: datetime, reason: str) -> None:
    rows = await session.execute(
        select(TaskAssignment).where(
            TaskAssignment.task_id == review.id,
            TaskAssignment.assignment_role == "assignee",
            TaskAssignment.ended_at.is_(None),
        )
    )
    for assignment in rows.scalars().all():
        assignment.ended_at = at
        assignment.end_reason = reason


async def start_review(
    session: AsyncSession, task: Task, reviewer_id: Optional[uuid.UUID], by: Optional[uuid.UUID]
) -> Optional[Task]:
    """
    The task has gone for review: its reviewer's review task, made once per round. An open one is
    kept (and given to `reviewer_id` if the checker changed). None when there is nobody to give
    it to, the company switched it off, or no task type fits.
    """
    if is_review_task(task):
        return None
    current = await open_review_task(session, task)
    if current is not None:
        await move_review(session, task, reviewer_id, by)
        return current
    if reviewer_id is None:
        return None

    effective, _ = get_event_override(await automatic_tasks_raw(session, task.organization_id), REVIEW_EVENT)
    if not effective.get("enabled", True):
        return None
    task_type = await _review_type(session, task.organization_id)
    if task_type is None:
        return None

    now = datetime.now(timezone.utc)
    round_no = len(await _review_tasks_of(session, task)) + 1
    due_in_days = effective.get("due_in_days")
    review = Task(
        organization_id=task.organization_id,
        code=await next_task_code(session, task.organization_id),
        link_key=f"{_key_prefix(task.id)}{round_no}",
        subject_type=REVIEW_SUBJECT,
        subject_id=task.id,
        # Not a task of the project: its progress and counts are the work, not the checking of it.
        work_unit_id=None,
        source="automatic",
        title=f"Review: {task.title}"[:255],
        description=f"Check {task.code} and pass it or send it back. This task closes by itself when you do.",
        owning_unit_id=task.owning_unit_id,
        origin_unit_id=task.owning_unit_id,
        scope_path=task.scope_path,
        assignee_user_id=reviewer_id,
        task_type_id=task_type.id,
        priority=task.priority,
        status="assigned",
        due_at=now + timedelta(days=int(due_in_days)) if due_in_days is not None else None,
        # Made by FBOS, not by the maker: it is never "given by" them (their own-records view, counts).
        created_by=None,
        attributes={
            "automatic_event": REVIEW_EVENT,
            "review_of": str(task.id),
            "review_of_code": task.code,
            "review_round": round_no,
        },
        version=1,
    )
    try:
        async with session.begin_nested():
            session.add(review)
            await session.flush()
    except IntegrityError:
        # Someone else made this round's review task at the same moment: theirs stands.
        return await open_review_task(session, task)
    # FBOS gives it out, not whoever handed the task in.
    _assign(session, review, reviewer_id, None)
    session.add(
        TaskStatusHistory(
            task_id=review.id, from_status=None, to_status="assigned", changed_by=None,
            reason=f"Created automatically ({REVIEW_EVENT})",
        )
    )
    await session.flush()
    return review


async def move_review(
    session: AsyncSession, task: Task, reviewer_id: Optional[uuid.UUID], by: Optional[uuid.UUID]
) -> None:
    """The checker changed while the task waits for review: the open review task follows them."""
    review = await open_review_task(session, task)
    if review is None or reviewer_id is None or review.assignee_user_id == reviewer_id:
        return
    now = datetime.now(timezone.utc)
    await _end_assignment(session, review, now, "Reviewer changed")
    review.assignee_user_id = reviewer_id
    _assign(session, review, reviewer_id, by)
    review.updated_at = now
    review.version += 1


async def finish_review(
    session: AsyncSession, task: Task, outcome: str, by: Optional[uuid.UUID], note: Optional[str] = None
) -> Optional[Task]:
    """
    The task left review. `passed` / `sent_back`: the review task is done, credited to `by` (who
    reviewed it). `cancelled`: no review happened, so it is cancelled.
    """
    review = await open_review_task(session, task)
    if review is None:
        return None
    now = datetime.now(timezone.utc)
    from_status = review.status
    attrs = dict(review.attributes or {})
    attrs["outcome"] = outcome
    if outcome == "cancelled":
        await _end_assignment(session, review, now, "Review not needed")
        review.status = "cancelled"
        reason = note or "The task it checks no longer waits for review"
    else:
        if by is not None and by != review.assignee_user_id:
            await _end_assignment(session, review, now, "Reviewed by someone else")
            review.assignee_user_id = by
            _assign(session, review, by, by)
        await _end_assignment(session, review, now, outcome)
        review.status = "done"
        review.completed_at = now
        review.completed_by_assignee_id = review.assignee_user_id
        review.progress_pct = 100
        reason = "Passed" if outcome == "passed" else "Sent back for changes"
        if note and note.strip():
            reason = f"{reason}: {note.strip()}"
    review.attributes = attrs
    review.updated_at = now
    review.version += 1
    session.add(
        TaskStatusHistory(task_id=review.id, from_status=from_status, to_status=review.status, changed_by=by, reason=reason)
    )
    return review


def outcome_of(from_status: Optional[str], to_status: str, handed_over: bool) -> Optional[str]:
    """
    What leaving `from_status` for `to_status` means for the review: None while it still waits
    (or it never was in review, or is only blocked for now).
    """
    if from_status not in REVIEW_STATUSES or to_status in REVIEW_STATUSES or to_status in ("blocked", "on_hold"):
        return None
    if to_status == "cancelled" or handed_over:
        return "cancelled"
    return "passed" if to_status == "done" else "sent_back"


# --- Reviews done before review tasks existed (one-off back-fill) -------------------------


@dataclass
class BackfillReport:
    reviews_found: int = 0
    already_recorded: int = 0
    created: int = 0
    skipped_no_type: int = 0
    by_reviewer: dict[uuid.UUID, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _PastReview:
    key: str  # stays the same for this review, so running again adds nothing twice
    task_id: uuid.UUID
    reviewer_id: uuid.UUID
    at: datetime
    outcome: str
    note: Optional[str]


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


async def _past_reviews(session: AsyncSession, org_id: Optional[uuid.UUID]) -> list[_PastReview]:
    """Every review done so far: a task's review rounds, and its workflow's review stages passed or sent back."""
    rounds = select(TaskReview).join(Task, Task.id == TaskReview.task_id)
    if org_id is not None:
        rounds = rounds.where(Task.organization_id == org_id)
    found = [
        _PastReview(
            key=f"r{row.id}", task_id=row.task_id, reviewer_id=row.reviewer_id, at=_aware(row.reviewed_at),
            outcome="passed" if row.result == "pass" else "sent_back", note=row.feedback,
        )
        for row in (await session.execute(rounds)).scalars().all()
    ]

    from_stage, to_stage = aliased(Stage), aliased(Stage)
    stage_rows = (
        select(StageRun, WorkflowInstance.subject_id, from_stage, to_stage)
        .join(WorkflowInstance, WorkflowInstance.id == StageRun.instance_id)
        .join(from_stage, from_stage.id == StageRun.stage_id)
        .join(Transition, Transition.id == StageRun.exited_via_transition_id)
        .join(to_stage, to_stage.id == Transition.to_stage_id)
        .where(
            WorkflowInstance.subject_type == WORKFLOW_TASK_SUBJECT,
            from_stage.status_category == REVIEW_CATEGORY,
            StageRun.exited_at.is_not(None),
            StageRun.performed_by.is_not(None),
        )
    )
    if org_id is not None:
        stage_rows = stage_rows.where(WorkflowInstance.organization_id == org_id)
    for run, task_id, left, entered in (await session.execute(stage_rows)).all():
        if entered.status_category == "cancelled":
            continue
        found.append(
            _PastReview(
                key=f"s{run.id}", task_id=task_id, reviewer_id=run.performed_by, at=_aware(run.exited_at),
                outcome="sent_back" if is_send_back_transition(left, entered) else "passed", note=None,
            )
        )
    return found


async def _live_reviews_done(session: AsyncSession, task_ids: set[uuid.UUID]) -> dict[tuple[uuid.UUID, uuid.UUID], int]:
    """How many review tasks made as they happened (not by this back-fill) each reviewer finished, per task."""
    rows = await session.execute(
        select(Task.subject_id, Task.assignee_user_id, Task.link_key).where(
            Task.subject_type == REVIEW_SUBJECT, Task.subject_id.in_(task_ids), Task.status == "done",
            Task.link_key.like(f"{REVIEW_EVENT}:%"),
        )
    )
    counts: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
    for subject_id, assignee_id, link_key in rows.all():
        if link_key.rsplit(":", 1)[-1].isdigit():  # live keys end in the round number
            counts[(subject_id, assignee_id)] = counts.get((subject_id, assignee_id), 0) + 1
    return counts


async def backfill_review_tasks(
    session: AsyncSession, organization_id: Optional[uuid.UUID] = None, apply: bool = False
) -> BackfillReport:
    """
    Each review done before review tasks existed becomes a done review task of its reviewer, dated
    when they reviewed (no due date, so it moves no on-time figure). Report only unless `apply`;
    safe to repeat (each review has its own link key). Commits nothing: the caller does.
    """
    report = BackfillReport()
    reviews = await _past_reviews(session, organization_id)
    report.reviews_found = len(reviews)
    if not reviews:
        return report

    task_ids = {review.task_id for review in reviews}
    tasks = {
        task.id: task
        for task in (await session.execute(select(Task).where(Task.id.in_(task_ids)))).scalars().all()
    }
    keys = {f"{_key_prefix(review.task_id)}{review.key}" for review in reviews}
    recorded = set(
        (await session.execute(select(Task.link_key).where(Task.link_key.in_(keys)))).scalars().all()
    )
    live = await _live_reviews_done(session, task_ids)
    types: dict[uuid.UUID, Optional[TaskType]] = {}
    to_make: list[tuple[_PastReview, Task, TaskType, str]] = []

    # Newest first: a review done since review tasks exist already has its (live) task, and those
    # are always a reviewer's latest reviews of that task.
    for review in sorted(reviews, key=lambda r: r.at, reverse=True):
        task = tasks.get(review.task_id)
        if task is None or is_review_task(task):
            continue
        link_key = f"{_key_prefix(task.id)}{review.key}"
        pair = (review.task_id, review.reviewer_id)
        if link_key in recorded or live.get(pair, 0) > 0:
            if link_key not in recorded:
                live[pair] -= 1
            report.already_recorded += 1
            continue
        if task.organization_id not in types:
            types[task.organization_id] = await _review_type(session, task.organization_id)
        task_type = types[task.organization_id]
        if task_type is None:
            report.skipped_no_type += 1
            continue
        report.created += 1
        report.by_reviewer[review.reviewer_id] = report.by_reviewer.get(review.reviewer_id, 0) + 1
        to_make.append((review, task, task_type, link_key))

    if not apply:
        return report
    for review, task, task_type, link_key in reversed(to_make):  # oldest first: codes follow the dates
        done = Task(
            organization_id=task.organization_id,
            code=await next_task_code(session, task.organization_id),
            link_key=link_key,
            subject_type=REVIEW_SUBJECT,
            subject_id=task.id,
            source="automatic",
            title=f"Review: {task.title}"[:255],
            description=f"Review of {task.code}, recorded from the reviews done before review tasks existed.",
            owning_unit_id=task.owning_unit_id,
            origin_unit_id=task.owning_unit_id,
            scope_path=task.scope_path,
            assignee_user_id=review.reviewer_id,
            task_type_id=task_type.id,
            priority=task.priority,
            status="done",
            progress_pct=100,
            completed_at=review.at,
            completed_by_assignee_id=review.reviewer_id,
            created_at=review.at,
            updated_at=review.at,
            attributes={
                "automatic_event": REVIEW_EVENT,
                "review_of": str(task.id),
                "review_of_code": task.code,
                "outcome": review.outcome,
                "recorded_later": True,
            },
            version=1,
        )
        session.add(done)
        await session.flush()
        session.add(
            TaskAssignment(
                task_id=done.id, unit_id=done.owning_unit_id, user_id=review.reviewer_id, assignment_role="assignee",
                assigned_at=review.at, ended_at=review.at, end_reason=review.outcome,
            )
        )
        reason = "Passed" if review.outcome == "passed" else "Sent back for changes"
        session.add(
            TaskStatusHistory(
                task_id=done.id, from_status=None, to_status="done", changed_by=review.reviewer_id,
                changed_at=review.at, reason=f"{reason} (recorded later)",
            )
        )
    await session.flush()
    return report
