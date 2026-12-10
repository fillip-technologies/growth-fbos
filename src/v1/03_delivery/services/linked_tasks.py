"""
Idempotent creation and automatic closing of linked tasks from domain events (T5-1).
Respects per-company `automatic_tasks` settings (all canonical W5 events on by default).
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TeamMembersUnavailableError, ValidationFailedError
from models.task import ChecklistItem, Task
from models.task_assignment import TaskAssignment
from models.task_template import TaskType
from models.task_tracking import TaskStatusHistory
from schemas.linked_tasks import (
    LinkedTaskCloseRequest,
    LinkedTaskCloseResult,
    LinkedTaskResult,
    LinkedTaskUpsertRequest,
)
from services import notifications as notify
from services.assignee_rules import (
    PositionHolderLookup,
    RevenueOwnerLookup,
    resolve_assignee_rule,
    validate_assignee_rule_dict,
)
from services.assignees import PeopleDirectory, keep_if_assignable
from services.automatic_tasks import get_event_override
from services.codes import next_task_code
from services.settings import automatic_tasks_raw
from services.tasks import resolve_scope_path

_PROJECT_SUBJECTS = frozenset({"work.work_unit", "project", "work_unit", "delivery.work_unit"})


async def _pick_task_type(session: AsyncSession, org_id: uuid.UUID, preferred_code: str) -> TaskType:
    """Resolve requested task_type_code, falling back cleanly to task / general / first org type."""
    candidates = [preferred_code, "task", "general"]
    rows = (
        await session.execute(
            select(TaskType).where(or_(TaskType.organization_id == org_id, TaskType.organization_id.is_(None)))
        )
    ).scalars().all()
    by_code: dict[str, TaskType] = {}
    for row in rows:
        # Org-specific override wins over global built-in with same code.
        if row.code not in by_code or row.organization_id == org_id:
            by_code[row.code] = row
    for code in candidates:
        if code in by_code:
            return by_code[code]
    if rows:
        return rows[0]
    raise ValidationFailedError("task_type_code", f"No task type available for organization {org_id}.")


async def upsert_linked_task(
    session: AsyncSession,
    payload: LinkedTaskUpsertRequest,
    *,
    people: Optional[PeopleDirectory] = None,
    revenue: Optional[RevenueOwnerLookup] = None,
    people_hr: Optional[PositionHolderLookup] = None,
) -> LinkedTaskResult:
    org_id = payload.organization_id
    link_key = payload.link_key.strip()
    if not link_key:
        raise ValidationFailedError("link_key", "link_key must not be blank.")

    # Idempotent fast-path: same (organization_id, link_key) never creates a second task.
    existing = (
        await session.execute(
            select(Task).where(Task.organization_id == org_id, Task.link_key == link_key)
        )
    ).scalars().first()
    if existing is not None:
        return LinkedTaskResult(
            created=False,
            skipped=False,
            link_key=link_key,
            task_id=existing.id,
            code=existing.code,
            status=existing.status,
            assignee_user_id=existing.assignee_user_id,
        )

    now = datetime.now(timezone.utc)
    raw_settings = await automatic_tasks_raw(session, org_id)
    effective_cfg: dict = {}
    explicit_override: dict = {}
    if payload.event_key:
        effective_cfg, explicit_override = get_event_override(raw_settings, payload.event_key)
        if not effective_cfg.get("enabled", True):
            return LinkedTaskResult(
                created=False,
                skipped=True,
                reason="disabled",
                link_key=link_key,
            )

    # Validate incoming rule if present
    payload_rule: Optional[dict] = None
    if payload.assignee_rule is not None:
        try:
            payload_rule = validate_assignee_rule_dict(payload.assignee_rule)
        except ValueError as exc:
            raise ValidationFailedError("assignee_rule", str(exc)) from exc

    # Company setting overrides take precedence over event defaults when explicitly configured
    override_rule = explicit_override.get("assignee_rule")
    if "assignee_rule" in explicit_override:
        effective_rule = override_rule
    else:
        effective_rule = payload_rule if payload_rule is not None else effective_cfg.get("assignee_rule")

    if "due_in_days" in explicit_override and explicit_override["due_in_days"] is not None:
        due_at: Optional[datetime] = now + timedelta(days=int(explicit_override["due_in_days"]))
    elif payload.due_at is not None:
        due_at = payload.due_at
    elif payload.due_in_days is not None:
        due_at = now + timedelta(days=payload.due_in_days)
    elif effective_cfg.get("due_in_days") is not None:
        due_at = now + timedelta(days=int(effective_cfg["due_in_days"]))
    else:
        due_at = None

    subject_type = payload.subject.type if payload.subject else None
    subject_id = payload.subject.id if payload.subject else None
    work_unit_id = subject_id if subject_type and subject_type.lower() in _PROJECT_SUBJECTS else None

    # Resolve assignee (company override / rule / direct user)
    assignee_id: Optional[uuid.UUID] = None
    if effective_rule is not None and people is not None:
        assignee_id = await resolve_assignee_rule(
            session,
            people,
            org_id,
            effective_rule,
            owning_unit_id=payload.owning_unit_id,
            creator_id=payload.created_by,
            reference_user_id=payload.assignee_user_id,
            subject_type=subject_type,
            subject_id=subject_id,
            work_unit_id=work_unit_id,
            revenue=revenue,
            people_hr=people_hr,
        )
    if assignee_id is None and override_rule is None and payload.assignee_user_id is not None:
        if people is not None:
            try:
                if await people.people(org_id, user_id=payload.assignee_user_id):
                    assignee_id = await keep_if_assignable(
                        session, people, org_id, payload.owning_unit_id, payload.assignee_user_id
                    )
            except TeamMembersUnavailableError:
                assignee_id = payload.assignee_user_id
        else:
            assignee_id = payload.assignee_user_id

    # S6-4 alignment: place teamless automatic task under assignee's home team if available
    owning_unit_id = payload.owning_unit_id
    if owning_unit_id is None and assignee_id is not None and people is not None:
        try:
            matched = await people.people(org_id, user_id=assignee_id)
            if matched and matched[0].home_unit_id is not None:
                owning_unit_id = matched[0].home_unit_id
        except TeamMembersUnavailableError:
            owning_unit_id = None

    task_type = await _pick_task_type(session, org_id, payload.task_type_code)
    scope_path = await resolve_scope_path(people, org_id, owning_unit_id)
    status_val = "assigned" if assignee_id is not None else "open"

    task = Task(
        organization_id=org_id,
        code=await next_task_code(session, org_id),
        link_key=link_key,
        subject_type=subject_type,
        subject_id=subject_id,
        work_unit_id=work_unit_id,
        source="automatic",
        title=payload.title[:255],
        description=payload.description,
        owning_unit_id=owning_unit_id,
        origin_unit_id=owning_unit_id,
        scope_path=scope_path,
        assignee_user_id=assignee_id,
        assignee_rule=effective_rule,
        # Made for its own creator with no home team found: theirs alone, as a personal task.
        personal=owning_unit_id is None and payload.created_by is not None and payload.created_by == assignee_id,
        task_type_id=task_type.id,
        priority=payload.priority,
        status=status_val,
        due_at=due_at,
        created_by=payload.created_by,
        attributes={"automatic_event": payload.event_key} if payload.event_key else None,
        version=1,
    )
    session.add(task)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(
                select(Task).where(Task.organization_id == org_id, Task.link_key == link_key)
            )
        ).scalars().first()
        if existing is None:
            raise
        return LinkedTaskResult(
            created=False,
            skipped=False,
            link_key=link_key,
            task_id=existing.id,
            code=existing.code,
            status=existing.status,
            assignee_user_id=existing.assignee_user_id,
        )

    for idx, item in enumerate(payload.checklist):
        session.add(
            ChecklistItem(
                task_id=task.id,
                text=item.text,
                mandatory=item.mandatory,
                seq=idx,
            )
        )

    if assignee_id is not None:
        session.add(
            TaskAssignment(
                task_id=task.id,
                unit_id=owning_unit_id,
                user_id=assignee_id,
                assignment_role="assignee",
                assigned_by=payload.created_by,
            )
        )
        notify.assigned(session, task, payload.created_by)
    elif effective_rule is not None and owning_unit_id is not None:
        notify.unassigned_place_holder(session, task, payload.created_by)

    session.add(
        TaskStatusHistory(
            task_id=task.id,
            from_status=None,
            to_status=status_val,
            changed_by=payload.created_by,
            reason=f"Created automatically ({payload.event_key})" if payload.event_key else "Created automatically",
        )
    )
    await session.flush()
    return LinkedTaskResult(
        created=True,
        skipped=False,
        link_key=link_key,
        task_id=task.id,
        code=task.code,
        status=task.status,
        assignee_user_id=task.assignee_user_id,
    )


async def close_linked_task(
    session: AsyncSession,
    payload: LinkedTaskCloseRequest,
) -> LinkedTaskCloseResult:
    link_key = payload.link_key.strip()
    existing = (
        await session.execute(
            select(Task).where(Task.organization_id == payload.organization_id, Task.link_key == link_key)
        )
    ).scalars().first()
    if existing is None:
        return LinkedTaskCloseResult(closed=False, already_closed=False, link_key=link_key)
    if existing.status in ("done", "cancelled"):
        return LinkedTaskCloseResult(
            closed=False,
            already_closed=True,
            link_key=link_key,
            task_id=existing.id,
            status=existing.status,
        )

    now = datetime.now(timezone.utc)
    open_assignments = (
        await session.execute(
            select(TaskAssignment).where(
                TaskAssignment.task_id == existing.id,
                TaskAssignment.assignment_role == "assignee",
                TaskAssignment.ended_at.is_(None),
            )
        )
    ).scalars().all()
    for assignment in open_assignments:
        assignment.ended_at = now
        assignment.end_reason = payload.outcome or "linked_event_closed"

    prev_status = existing.status
    existing.status = "done"
    existing.completed_at = now
    existing.completed_by_assignee_id = existing.assignee_user_id
    existing.progress_pct = 100
    attrs = dict(existing.attributes or {})
    if payload.outcome:
        attrs["outcome"] = payload.outcome
    if payload.note:
        attrs["close_note"] = payload.note
    if attrs:
        existing.attributes = attrs
    existing.updated_at = now
    existing.version += 1

    session.add(
        TaskStatusHistory(
            task_id=existing.id,
            from_status=prev_status,
            to_status="done",
            changed_by=payload.actor_user_id,
            reason=payload.note or payload.outcome or "Closed automatically by linked record event",
        )
    )
    await session.flush()
    return LinkedTaskCloseResult(
        closed=True,
        already_closed=False,
        link_key=link_key,
        task_id=existing.id,
        status=existing.status,
    )
