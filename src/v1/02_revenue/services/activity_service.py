from datetime import datetime, timezone
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientNotFoundError,
    ContractNotFoundError,
    LeadNotFoundError,
    OpportunityNotFoundError,
    SubjectTypeUnsupportedError,
)
from models.activity import Activity
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from schemas.activity import (
    ActivityLogged,
    ActivityCreate,
    ActivityResponse,
    ActivitySource,
    InternalActivityCreate,
    SubjectRef,
)
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.opportunity import UserRef
from services.activity_tasks import (
    ActivityForTask,
    ActivityTaskResult,
    DeliveryCaller,
    activity_row,
    activity_title,
    has_tasks,
    summary_line,
    tasks_for_activity,
)
from services.outbox_tasks import queue_linked_task, queue_linked_task_close


def format_activity_response(act: Activity) -> ActivityResponse:
    return ActivityResponse(
        id=act.id,
        subject=SubjectRef(type=act.subject_type, id=act.subject_id, label=f"{act.subject_type}:{str(act.subject_id)[:8]}"),
        activity_type=act.activity_type,
        occurred_at=act.occurred_at,
        summary=act.summary or "",
        outcome=act.outcome,
        owner=UserRef(id=act.owner_user_id, name="Activity Owner"),
        source=ActivitySource(type=act.source_type, id=act.source_id) if act.source_type and act.source_id else None,
        requirements=act.requirements,
        expectations=act.expectations,
        next_action=act.next_action,
        follow_up_on=act.follow_up_on,
    )


def _naive_utc(moment: datetime) -> datetime:
    """Stored without a zone, in UTC: a moment given with its offset is converted first."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def _decode_activity_cursor(cursor: Optional[str]) -> tuple[Optional[datetime], Optional[uuid.UUID]]:
    if not cursor:
        return None, None
    data = decode_cursor(cursor)
    if not data.get("occurred_at") or not data.get("id"):
        return None, None
    try:
        return _naive_utc(datetime.fromisoformat(str(data["occurred_at"]))), uuid.UUID(str(data["id"]))
    except (TypeError, ValueError):
        return None, None


def _apply_activity_cursor(query, cursor: Optional[str]):
    occurred_at, last_id = _decode_activity_cursor(cursor)
    if occurred_at is not None and last_id is not None:
        query = query.where(
            (Activity.occurred_at < occurred_at)
            | ((Activity.occurred_at == occurred_at) & (Activity.id < last_id))
        )
    return query


def _next_activity_cursor(data_rows: list[Activity], has_more: bool) -> Optional[str]:
    if not has_more or not data_rows:
        return None
    last = data_rows[-1]
    return encode_cursor({"occurred_at": last.occurred_at.isoformat(), "id": str(last.id)})


async def _ensure_subject_exists(
    session: AsyncSession, org_id: uuid.UUID, raw_subject_type: str, subject_id: uuid.UUID
) -> str:
    subject_type = _TIMELINE_SUBJECTS.get(raw_subject_type, raw_subject_type)
    if subject_type not in _RECORDS:
        raise SubjectTypeUnsupportedError(raw_subject_type)
    model, not_found = _RECORDS[subject_type]
    record = (
        await session.execute(select(model.id).where(model.id == subject_id, model.organization_id == org_id))
    ).first()
    if record is None:
        raise not_found(str(subject_id))
    return subject_type


# Other services name revenue's records `revenue.*`; activities keep the timeline's `commercial.*`.
_TIMELINE_SUBJECTS = {
    "revenue.lead": "commercial.lead",
    "revenue.opportunity": "commercial.opportunity",
    "revenue.contract": "commercial.contract",
    "revenue.client": "commercial.client",
}
_RECORDS = {
    "commercial.lead": (Lead, LeadNotFoundError),
    "commercial.opportunity": (Opportunity, OpportunityNotFoundError),
    "commercial.contract": (Contract, ContractNotFoundError),
    "commercial.client": (Client, ClientNotFoundError),
}


class ActivityService:
    @staticmethod
    async def list_activities(
        session: AsyncSession,
        org_id: uuid.UUID,
        subject_type: Optional[str] = None,
        subject_id: Optional[uuid.UUID] = None,
        owner_user_id: Optional[uuid.UUID] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
    ) -> PageResponse[ActivityResponse]:
        query = select(Activity).where(Activity.organization_id == org_id)

        if subject_type:
            query = query.where(Activity.subject_type == subject_type)
        if subject_id:
            query = query.where(Activity.subject_id == subject_id)
        if owner_user_id:
            query = query.where(Activity.owner_user_id == owner_user_id)

        query = _apply_activity_cursor(query, cursor)
        query = query.order_by(Activity.occurred_at.desc(), Activity.id.desc()).limit(limit + 1)
        res = await session.execute(query)
        rows = list(res.scalars().all())

        has_more = len(rows) > limit
        data_rows = rows[:limit]
        next_cursor = _next_activity_cursor(data_rows, has_more)

        return PageResponse(
            data=[format_activity_response(act) for act in data_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    @staticmethod
    async def log_activity(
        session: AsyncSession,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: ActivityCreate,
        delivery: DeliveryCaller,
    ) -> ActivityLogged:
        """
        An activity on a record's timeline. On a lead, opportunity or contract delivery keeps its
        task first (services/activity_tasks.py): one of the caller's tasks it finishes, or a new
        one already done, and the follow-up task; the activity names that task as its source.
        """
        subject_type = await _ensure_subject_exists(session, org_id, payload.subject.type, payload.subject.id)
        tasks = ActivityTaskResult()
        if has_tasks(subject_type):
            about = ActivityForTask(
                subject_type=subject_type,
                subject_id=payload.subject.id,
                activity_type=payload.activity_type,
                title=activity_title(payload.activity_type, summary_line(payload.summary)),
                summary=payload.summary,
                follow_up_at=payload.follow_up.due_at if payload.follow_up else None,
                follow_up_title=payload.follow_up.title if payload.follow_up else None,
            )
            tasks = await tasks_for_activity(delivery, org_id, about, payload.task)
        activity = await activity_row(session, org_id, subject_type, payload.subject.id, tasks)
        activity.activity_type = payload.activity_type
        activity.owner_user_id = user_id
        activity.occurred_at = _naive_utc(payload.occurred_at)
        activity.summary = payload.summary
        activity.outcome = payload.outcome
        # The follow-up is kept on the activity: what to do next, and by when.
        if payload.follow_up:
            activity.next_action = payload.follow_up.title
            activity.follow_up_on = _naive_utc(payload.follow_up.due_at).date()
        if subject_type == "commercial.lead":
            lead = await session.get(Lead, payload.subject.id)
            queue_linked_task_close(
                session,
                org_id,
                aggregate_type="lead",
                aggregate_id=payload.subject.id,
                link_key=f"revenue.lead:{payload.subject.id}:call",
                outcome="activity_logged",
                actor_user_id=user_id,
            )
            if lead is not None and lead.next_follow_up_on is not None:
                queue_linked_task_close(
                    session,
                    org_id,
                    aggregate_type="lead",
                    aggregate_id=lead.id,
                    link_key=f"revenue.lead:{lead.id}:follow_up:{lead.next_follow_up_on.isoformat()}",
                    outcome="activity_logged",
                    actor_user_id=user_id,
                )
            if payload.follow_up and lead is not None:
                who = lead.contact_name or lead.company_name or lead.name
                fdate = _naive_utc(payload.follow_up.due_at).date()
                queue_linked_task(
                    session,
                    org_id,
                    aggregate_type="lead",
                    aggregate_id=lead.id,
                    link_key=f"revenue.lead:{lead.id}:follow_up:{fdate.isoformat()}",
                    event_key="revenue.lead.follow_up",
                    title=f"Follow up {who}",
                    subject_type="revenue.lead",
                    subject_id=lead.id,
                    task_type_code="follow_up",
                    assignee_user_id=lead.owner_user_id,
                    assignee_rule={"type": "record_owner"},
                    due_at=payload.follow_up.due_at,
                    created_by=user_id,
                )
        await session.flush()
        return ActivityLogged(
            **format_activity_response(activity).model_dump(), task=tasks.task, follow_up_task=tasks.follow_up_task,
        )


async def log_from_source(session: AsyncSession, data: InternalActivityCreate) -> tuple[ActivityResponse, bool]:
    """
    An activity another service logs from one of its records (a finished delivery task), once:
    the same source again returns the activity already logged. The subject must be a lead,
    opportunity or contract of the organization. Returns the activity and whether it is new.
    """
    subject_type = await _ensure_subject_exists(session, data.organization_id, data.subject.type, data.subject.id)

    async def logged() -> Optional[Activity]:
        found = await session.execute(
            select(Activity).where(
                Activity.organization_id == data.organization_id,
                Activity.source_type == data.source.type,
                Activity.source_id == data.source.id,
            )
        )
        return found.scalars().first()

    existing = await logged()
    if existing is not None:
        return format_activity_response(existing), False
    activity = Activity(
        organization_id=data.organization_id,
        subject_type=subject_type,
        subject_id=data.subject.id,
        activity_type=data.activity_type,
        owner_user_id=data.owner_user_id,
        occurred_at=_naive_utc(data.occurred_at),
        summary=data.summary,
        outcome=data.outcome,
        source_type=data.source.type,
        source_id=data.source.id,
    )
    try:
        async with session.begin_nested():
            session.add(activity)
    except IntegrityError:
        # The same source logged at the same moment by another request: that one stands.
        existing = await logged()
        if existing is None:
            raise
        return format_activity_response(existing), False
    return format_activity_response(activity), True
