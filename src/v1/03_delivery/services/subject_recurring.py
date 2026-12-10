"""Idempotent sync of subject-linked recurring task rules (e.g. campaign checklist while live, AD-5)."""

from datetime import datetime, timezone
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TaskTypeNotFoundError
from models.task_template import RecurringTaskRule, TaskType
from models.task_type_profile import TaskTypeProfile
from services.calendars import working_calendars
from services.task_profiles import as_utc
from services.tasks import adjusted_rule_occurrences, task_type_by_code, visible_task_types


class RecurringSyncItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=60)
    title: str = Field(..., min_length=1, max_length=255)
    rrule: str = Field(..., min_length=1, max_length=500)
    due_in_days: int = Field(0, ge=0, le=30)


class SubjectRecurringSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    subject_type: str = Field(..., min_length=1, max_length=100)
    subject_id: uuid.UUID
    target_status: Literal["active", "paused", "ended"] = "active"
    actor_user_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None
    owning_unit_id: Optional[uuid.UUID] = None
    items: list[RecurringSyncItem] = Field(default_factory=list, max_length=20)
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


class SubjectRecurringSyncResponse(BaseModel):
    rule_ids: list[uuid.UUID] = Field(default_factory=list)
    ended_rule_ids: list[uuid.UUID] = Field(default_factory=list)


async def _resolve_default_task_type_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    try:
        task_type, profile = await task_type_by_code(session, org_id, "task")
        if not profile.archived:
            return task_type.code
    except TaskTypeNotFoundError:
        pass
    row = (
        await session.execute(
            select(TaskType.code)
            .outerjoin(TaskTypeProfile, TaskTypeProfile.task_type_id == TaskType.id)
            .where(visible_task_types(org_id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row:
        return row
    raise TaskTypeNotFoundError("task")


def _item_code(rule: RecurringTaskRule) -> Optional[str]:
    attrs = ((rule.blueprint or {}).get("attributes") or {}) if isinstance(rule.blueprint, dict) else {}
    code = attrs.get("checklist_item")
    return str(code) if code else None


async def sync_subject_recurring_rules(
    session: AsyncSession,
    payload: SubjectRecurringSyncRequest,
) -> SubjectRecurringSyncResponse:
    # Fetch calendars outside any DB writes so no HTTP waits happen inside an open write TX.
    calendars = await working_calendars.of(payload.organization_id)
    cal = calendars.for_unit(payload.owning_unit_id) if calendars else None

    existing = list(
        (
            await session.execute(
                select(RecurringTaskRule)
                .where(
                    RecurringTaskRule.organization_id == payload.organization_id,
                    RecurringTaskRule.subject_type == payload.subject_type,
                    RecurringTaskRule.subject_id == payload.subject_id,
                    RecurringTaskRule.status != "ended",
                )
                .order_by(RecurringTaskRule.id)
            )
        ).scalars().all()
    )

    ended_ids: list[uuid.UUID] = []
    kept_ids: list[uuid.UUID] = []

    if payload.target_status == "ended":
        for rule in existing:
            rule.status = "ended"
            rule.version = (rule.version or 1) + 1
            ended_ids.append(rule.id)
        await session.flush()
        return SubjectRecurringSyncResponse(rule_ids=[], ended_rule_ids=ended_ids)

    if payload.target_status == "paused":
        for rule in existing:
            if rule.status == "active":
                rule.status = "paused"
                rule.version = (rule.version or 1) + 1
            kept_ids.append(rule.id)
        await session.flush()
        return SubjectRecurringSyncResponse(rule_ids=kept_ids, ended_rule_ids=[])

    # target_status == "active"
    task_type_code = await _resolve_default_task_type_code(session, payload.organization_id)
    starts_at = as_utc(payload.starts_at or datetime.now(timezone.utc)).replace(microsecond=0)
    ends_at = as_utc(payload.ends_at).replace(microsecond=0) if payload.ends_at else None

    by_code: dict[str, RecurringTaskRule] = {}
    extra_rules: list[RecurringTaskRule] = []
    for rule in existing:
        code = _item_code(rule)
        if code and code not in by_code:
            by_code[code] = rule
        else:
            extra_rules.append(rule)

    desired_codes: set[str] = set()
    assignee_rule = {"type": "unit_head"} if (payload.owner_user_id is None and payload.owning_unit_id is not None) else None

    for item in payload.items:
        desired_codes.add(item.code)
        initial = adjusted_rule_occurrences(
            item.rrule,
            [],
            starts_at,
            "UTC",
            "move_next",
            cal,
            ends_at=ends_at,
            max_items=5,
        )
        first_run = initial[0].scheduled_at if initial else None
        blueprint = {
            "title": item.title[:255],
            "task_type_code": task_type_code,
            "priority": "p3",
            "checklist": [],
            "attributes": {"checklist_item": item.code},
            "labels": ["campaign", item.code],
            "owning_unit_id": str(payload.owning_unit_id) if payload.owning_unit_id else None,
            "assignee_user_id": str(payload.owner_user_id) if payload.owner_user_id else None,
            "assignee_rule": assignee_rule,
            "subject": {"type": payload.subject_type, "id": str(payload.subject_id)},
        }

        rule = by_code.get(item.code)
        if rule is not None:
            if first_run is None:
                rule.status = "ended"
                rule.version = (rule.version or 1) + 1
                ended_ids.append(rule.id)
                continue
            was_paused = rule.status == "paused"
            rrule_changed = rule.rrule != item.rrule
            rule.owning_unit_id = payload.owning_unit_id
            rule.assignee_user_id = payload.owner_user_id
            rule.assignee_rule = assignee_rule
            rule.rrule = item.rrule
            rule.ends_at = ends_at
            rule.due_in_days = item.due_in_days
            rule.labels = ["campaign", item.code]
            rule.blueprint = blueprint
            rule.status = "active"
            if was_paused or rrule_changed:
                rule.next_run_at = first_run
            rule.version = (rule.version or 1) + 1
            kept_ids.append(rule.id)
        else:
            if first_run is None:
                continue
            rule = RecurringTaskRule(
                id=uuid.uuid4(),
                template_id=None,
                organization_id=payload.organization_id,
                subject_type=payload.subject_type,
                subject_id=payload.subject_id,
                owning_unit_id=payload.owning_unit_id,
                rrule=item.rrule,
                rdates=None,
                timezone="UTC",
                series_start=starts_at,
                next_run_at=first_run,
                ends_at=ends_at,
                status="active",
                assignee_user_id=payload.owner_user_id,
                reviewer_user_id=None,
                due_in_days=item.due_in_days,
                labels=["campaign", item.code],
                blueprint=blueprint,
                assignee_rule=assignee_rule,
                on_non_working_day="move_next",
                mode="schedule",
                created_by=payload.actor_user_id,
                version=1,
            )
            session.add(rule)
            kept_ids.append(rule.id)

    for code, rule in by_code.items():
        if code not in desired_codes:
            rule.status = "ended"
            rule.version = (rule.version or 1) + 1
            ended_ids.append(rule.id)
    for rule in extra_rules:
        rule.status = "ended"
        rule.version = (rule.version or 1) + 1
        ended_ids.append(rule.id)

    await session.flush()
    return SubjectRecurringSyncResponse(rule_ids=kept_ids, ended_rule_ids=ended_ids)
