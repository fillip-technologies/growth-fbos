from datetime import datetime, timezone
import uuid
from typing import Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientNotFoundError,
    ContractNotFoundError,
    HistoryTargetInvalidError,
    LeadNotFoundError,
    MeetingAlreadyLoggedError,
    OpportunityNotFoundError,
    SubjectTypeUnsupportedError,
)
from models.activity import Activity
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from schemas.activity import (
    ActivityCreate,
    ActivityHistoryItem,
    ActivityLogged,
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
        meeting_id=act.meeting_id,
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


async def _find_meeting_activity(
    session: AsyncSession,
    org_id: uuid.UUID,
    meeting_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> Optional[Activity]:
    found = await session.execute(
        select(Activity).where(
            Activity.organization_id == org_id,
            Activity.meeting_id == meeting_id,
            Activity.subject_type == subject_type,
            Activity.subject_id == subject_id,
        )
    )
    return found.scalars().first()


def _meeting_source_id(meeting_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID) -> uuid.UUID:
    # `(organization_id, source_type, source_id)` is unique per organization, and an approved meeting
    # can feed both a sales record and its customer; hashing `(subject_type, subject_id)` onto
    # `meeting_id` gives each target record its own deterministic source id.
    return uuid.uuid5(meeting_id, f"{subject_type}:{subject_id}")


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


def _record_lead_labels(lead_rows: list, labels: dict[uuid.UUID, str]) -> None:
    for lid, contact_name, company_name, fallback_name in lead_rows:
        labels[lid] = contact_name or company_name or fallback_name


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
    async def list_history(
        session: AsyncSession,
        org_id: uuid.UUID,
        client_id: Optional[uuid.UUID] = None,
        lead_id: Optional[uuid.UUID] = None,
        opportunity_id: Optional[uuid.UUID] = None,
        contract_id: Optional[uuid.UUID] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
    ) -> PageResponse[ActivityHistoryItem]:
        provided = sum(x is not None for x in (client_id, lead_id, opportunity_id, contract_id))
        if provided != 1:
            raise HistoryTargetInvalidError()

        resolved_client_id: Optional[uuid.UUID] = None
        seed_lead_ids: set[uuid.UUID] = set()
        seed_opp_ids: set[uuid.UUID] = set()
        seed_contract_ids: set[uuid.UUID] = set()

        if client_id is not None:
            exists_id = await session.scalar(
                select(Client.id).where(Client.id == client_id, Client.organization_id == org_id)
            )
            if exists_id is None:
                raise ClientNotFoundError(str(client_id))
            resolved_client_id = client_id
        elif lead_id is not None:
            lead_row = (
                await session.execute(
                    select(Lead.id, Lead.client_id).where(Lead.id == lead_id, Lead.organization_id == org_id)
                )
            ).first()
            if lead_row is None:
                raise LeadNotFoundError(str(lead_id))
            seed_lead_ids.add(lead_row[0])
            resolved_client_id = lead_row[1]
        elif opportunity_id is not None:
            opp_row = (
                await session.execute(
                    select(Opportunity.id, Opportunity.client_id).where(
                        Opportunity.id == opportunity_id, Opportunity.organization_id == org_id
                    )
                )
            ).first()
            if opp_row is None:
                raise OpportunityNotFoundError(str(opportunity_id))
            seed_opp_ids.add(opp_row[0])
            resolved_client_id = opp_row[1]
        elif contract_id is not None:
            contract_row = (
                await session.execute(
                    select(Contract.id, Contract.client_id).where(
                        Contract.id == contract_id, Contract.organization_id == org_id
                    )
                )
            ).first()
            if contract_row is None:
                raise ContractNotFoundError(str(contract_id))
            seed_contract_ids.add(contract_row[0])
            resolved_client_id = contract_row[1]

        # Batch-load every record in the sale chain and its label (one query per table).
        labels_by_type: dict[str, dict[uuid.UUID, str]] = {
            "commercial.client": {},
            "commercial.lead": {},
            "commercial.opportunity": {},
            "commercial.contract": {},
        }

        if resolved_client_id is not None:
            client_name = await session.scalar(
                select(Client.name).where(Client.id == resolved_client_id, Client.organization_id == org_id)
            )
            if client_name:
                labels_by_type["commercial.client"][resolved_client_id] = client_name

        lead_filters = []
        if resolved_client_id is not None:
            lead_filters.append(Lead.client_id == resolved_client_id)
        if seed_lead_ids:
            lead_filters.append(Lead.id.in_(seed_lead_ids))
        if lead_filters:
            lead_rows = (
                await session.execute(
                    select(Lead.id, Lead.contact_name, Lead.company_name, Lead.name).where(
                        Lead.organization_id == org_id, or_(*lead_filters)
                    )
                )
            ).all()
            _record_lead_labels(lead_rows, labels_by_type["commercial.lead"])

        opp_filters = []
        if resolved_client_id is not None:
            opp_filters.append(Opportunity.client_id == resolved_client_id)
        if labels_by_type["commercial.lead"]:
            opp_filters.append(Opportunity.lead_id.in_(labels_by_type["commercial.lead"].keys()))
        if seed_opp_ids:
            opp_filters.append(Opportunity.id.in_(seed_opp_ids))
        if opp_filters:
            opp_rows = (
                await session.execute(
                    select(Opportunity.id, Opportunity.name, Opportunity.lead_id).where(
                        Opportunity.organization_id == org_id, or_(*opp_filters)
                    )
                )
            ).all()
            opp_lead_ids: set[uuid.UUID] = set()
            for oid, name, opp_lead_id in opp_rows:
                labels_by_type["commercial.opportunity"][oid] = name
                if opp_lead_id is not None and opp_lead_id not in labels_by_type["commercial.lead"]:
                    opp_lead_ids.add(opp_lead_id)
            if opp_lead_ids:
                missing_lead_rows = (
                    await session.execute(
                        select(Lead.id, Lead.contact_name, Lead.company_name, Lead.name).where(
                            Lead.organization_id == org_id, Lead.id.in_(opp_lead_ids)
                        )
                    )
                ).all()
                _record_lead_labels(missing_lead_rows, labels_by_type["commercial.lead"])

        contract_filters = []
        if resolved_client_id is not None:
            contract_filters.append(Contract.client_id == resolved_client_id)
        if labels_by_type["commercial.opportunity"]:
            contract_filters.append(Contract.opportunity_id.in_(labels_by_type["commercial.opportunity"].keys()))
        if seed_contract_ids:
            contract_filters.append(Contract.id.in_(seed_contract_ids))
        if contract_filters:
            contract_rows = (
                await session.execute(
                    select(Contract.id, Contract.contract_no).where(
                        Contract.organization_id == org_id, or_(*contract_filters)
                    )
                )
            ).all()
            for cid, contract_no in contract_rows:
                labels_by_type["commercial.contract"][cid] = contract_no

        conditions = []
        if resolved_client_id is not None:
            conditions.append(
                and_(
                    Activity.subject_type.in_(("commercial.client", "client")),
                    Activity.subject_id == resolved_client_id,
                )
            )
        if labels_by_type["commercial.lead"]:
            conditions.append(
                and_(
                    Activity.subject_type == "commercial.lead",
                    Activity.subject_id.in_(labels_by_type["commercial.lead"].keys()),
                )
            )
        if labels_by_type["commercial.opportunity"]:
            conditions.append(
                and_(
                    Activity.subject_type == "commercial.opportunity",
                    Activity.subject_id.in_(labels_by_type["commercial.opportunity"].keys()),
                )
            )
        if labels_by_type["commercial.contract"]:
            conditions.append(
                and_(
                    Activity.subject_type == "commercial.contract",
                    Activity.subject_id.in_(labels_by_type["commercial.contract"].keys()),
                )
            )

        if not conditions:
            return PageResponse(data=[], page=PageMeta(next_cursor=None, has_more=False, limit=limit))

        query = select(Activity).where(Activity.organization_id == org_id, or_(*conditions))
        query = _apply_activity_cursor(query, cursor)
        query = query.order_by(Activity.occurred_at.desc(), Activity.id.desc()).limit(limit + 1)
        rows = list((await session.execute(query)).scalars().all())
        has_more = len(rows) > limit
        data_rows = rows[:limit]
        next_cursor = _next_activity_cursor(data_rows, has_more)

        items: list[ActivityHistoryItem] = []
        for act in data_rows:
            norm_type = "commercial.client" if act.subject_type == "client" else act.subject_type
            label = labels_by_type.get(norm_type, {}).get(act.subject_id)
            items.append(
                ActivityHistoryItem(
                    **format_activity_response(act).model_dump(),
                    on=SubjectRef(type=norm_type, id=act.subject_id, label=label),
                )
            )

        return PageResponse(
            data=items,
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
        if payload.meeting_id is not None:
            if await _find_meeting_activity(session, org_id, payload.meeting_id, subject_type, payload.subject.id):
                raise MeetingAlreadyLoggedError(payload.meeting_id)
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
        activity.meeting_id = payload.meeting_id
        # The follow-up is kept on the activity: what to do next, and by when.
        if payload.follow_up:
            activity.next_action = payload.follow_up.title
            activity.follow_up_on = _naive_utc(payload.follow_up.due_at).date()
        if payload.meeting_id is not None:
            try:
                async with session.begin_nested():
                    await session.flush()
            except IntegrityError as exc:
                if await _find_meeting_activity(session, org_id, payload.meeting_id, subject_type, payload.subject.id):
                    raise MeetingAlreadyLoggedError(payload.meeting_id) from exc
                raise
        # Website logs `commercial.lead` through `tasks_for_activity` only; closing the call task
        # and queueing the outbox follow-up is reserved for callers logging on raw `revenue.lead`.
        if payload.subject.type == "revenue.lead":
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


async def _update_synced_meeting(
    session: AsyncSession, activity: Activity, data: InternalActivityCreate
) -> tuple[ActivityResponse, bool]:
    # Only entries created by `management.meeting` sync are overwritten on re-approval;
    # a user's hand-logged meeting note stays intact.
    if activity.source_type == "management.meeting":
        activity.summary = data.summary
        activity.outcome = data.outcome
        await session.flush()
    return format_activity_response(activity), False


async def log_from_source(session: AsyncSession, data: InternalActivityCreate) -> tuple[ActivityResponse, bool]:
    """
    An activity another service logs from one of its records (a finished delivery task or approved
    meeting minutes). When `meeting_id` is set and an entry for `(meeting_id, subject)` was
    created by `management.meeting` sync, it is updated (`summary`, `outcome`) and returned as 200;
    a user's hand-logged entry is returned untouched as 200; otherwise created once per source.
    """
    subject_type = await _ensure_subject_exists(session, data.organization_id, data.subject.type, data.subject.id)

    if data.meeting_id is not None:
        existing_meeting = await _find_meeting_activity(
            session, data.organization_id, data.meeting_id, subject_type, data.subject.id
        )
        if existing_meeting is not None:
            return await _update_synced_meeting(session, existing_meeting, data)
        source_type = "management.meeting"
        source_id = _meeting_source_id(data.meeting_id, subject_type, data.subject.id)
    else:
        source_type = data.source.type
        source_id = data.source.id

    async def logged() -> Optional[Activity]:
        found = await session.execute(
            select(Activity).where(
                Activity.organization_id == data.organization_id,
                Activity.source_type == source_type,
                Activity.source_id == source_id,
            )
        )
        return found.scalars().first()

    if data.meeting_id is None:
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
        meeting_id=data.meeting_id,
        source_type=source_type,
        source_id=source_id,
    )
    try:
        async with session.begin_nested():
            session.add(activity)
    except IntegrityError:
        if data.meeting_id is not None:
            concurrent = await _find_meeting_activity(
                session, data.organization_id, data.meeting_id, subject_type, data.subject.id
            )
            if concurrent is not None:
                return await _update_synced_meeting(session, concurrent, data)
        # The same source logged at the same moment by another request: that one stands.
        existing = await logged()
        if existing is None:
            raise
        return format_activity_response(existing), False
    return format_activity_response(activity), True
