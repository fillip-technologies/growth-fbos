"""
Meetings & Minutes of Meeting: scheduling, attendance, agenda, proceedings, decisions, and action items.

Record-level rules live here on top of `management.meeting.*` permissions:
- `may_see`: `meeting.manage`, or `meeting.read` while organizer, chair, minute-taker, or attendee; else 404.
- `may_edit`: `meeting.manage`, or `meeting.write` while organizer or chair, and status in `scheduled`/`held`.
- `cancel`: `meeting.manage`, or `meeting.write` while organizer, and status == `scheduled`.
- Chair-only approval stays exclusively with `chair_user_id`, even against `meeting.manage`.
"""

import base64
import calendar
from datetime import date, datetime, time, timedelta, timezone
import logging
from typing import Any, Optional
from zoneinfo import ZoneInfo
import uuid

import httpx
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    AgendaItemHasMinutesError,
    EmailNotConfiguredError,
    InvalidStateTransitionError,
    ManagementServiceError,
    MeetingActionItemNotFoundError,
    MeetingAgendaItemNotFoundError,
    MeetingCancelledError,
    MeetingDecisionNotFoundError,
    MeetingMinutesNotFoundError,
    MeetingNotFoundError,
    MeetingSeriesNotFoundError,
    MinutesIncompleteError,
    MinutesLockedError,
    NotChairError,
    NotMinuteTakerError,
    PeopleDirectoryUnavailableError,
    PermissionDeniedError,
    SubjectLockedError,
    SubjectNotFoundError,
    UnknownReferenceError,
    ValidationFailedError,
)
from models.committee import Committee
from models.meeting import (
    Meeting,
    MeetingActionItem,
    MeetingAgendaItem,
    MeetingAttendee,
    MeetingDecision,
    MeetingMinutes,
    MeetingSeries,
)
from schemas.common import PageMeta, PageResponse, UserRef, decode_cursor, encode_cursor
from schemas.meeting import (
    ActionItemCreate,
    ActionItemOwnerUpdate,
    ActionItemUpdate,
    AgendaItemInput,
    AttendanceItem,
    AttendeeInput,
    DecisionCreate,
    DecisionUpdate,
    MeetingActionItemResponse,
    MeetingActionItemSummaryResponse,
    MeetingAgendaItemResponse,
    MeetingAttendeeResponse,
    MeetingCancel,
    MeetingCreate,
    MeetingDecisionResponse,
    MeetingDetailResponse,
    MeetingMinutesVersionResponse,
    MeetingPersonResponse,
    MeetingSeriesCreate,
    MeetingSeriesCreateResponse,
    MeetingSeriesNextInput,
    MeetingSeriesResponse,
    MeetingSeriesUpdate,
    MeetingSummaryResponse,
    MeetingUpdate,
    MinutesActionResponse,
    MinutesReopen,
    MinutesSendBack,
    OtherBusinessUpdate,
    ProceedingsUpdate,
)
from schemas.subject_access import SubjectAccessResponse
from services import minutes_pdf
from services.common import Directory, get_in_org
from services.communication_client import CommunicationClient
from services.delivery_client import DeliveryClient
from services.documents_client import DocumentsClient
from services.identity_client import Actor, IdentityClient
from services.local_time import format_zone_label, to_local, zone_named
from services.revenue_client import RevenueActivityClient

logger = logging.getLogger(__name__)
FORMER_MEMBER = "Former member"

EDITABLE_STATUSES = frozenset({"scheduled", "held"})
LOCKED_STATUSES = frozenset({"minutes_review", "approved"})


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_bound(raw: str, *, end_of_day: bool) -> datetime:
    cleaned = raw.strip()
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        try:
            day = date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValidationFailedError("to" if end_of_day else "from", "Invalid date format.") from exc
        clock = time(23, 59, 59, 999999) if end_of_day else time(0, 0, 0)
        return datetime.combine(day, clock, tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationFailedError("to" if end_of_day else "from", "Invalid date or datetime format.") from exc
    return _as_utc(parsed)


def _is_participant(actor: Actor, meeting: Meeting, attendees: list[MeetingAttendee]) -> bool:
    if actor.user_id in {meeting.organizer_user_id, meeting.chair_user_id, meeting.minute_taker_user_id}:
        return True
    return any(att.user_id == actor.user_id for att in attendees)


def _can_see(actor: Actor, meeting: Meeting, attendees: list[MeetingAttendee]) -> bool:
    if actor.has(permissions.MEETING_MANAGE):
        return True
    if not (actor.has(permissions.MEETING_READ) or actor.has(permissions.MEETING_WRITE)):
        return False
    return _is_participant(actor, meeting, attendees)


def _can_edit(actor: Actor, meeting: Meeting) -> bool:
    if meeting.status not in EDITABLE_STATUSES:
        return False
    if actor.has(permissions.MEETING_MANAGE):
        return True
    return actor.has(permissions.MEETING_WRITE) and actor.user_id in {
        meeting.organizer_user_id,
        meeting.chair_user_id,
    }


def _can_take_minutes(actor: Actor, meeting: Meeting, now: Optional[datetime] = None) -> bool:
    if meeting.status not in EDITABLE_STATUSES:
        return False
    current = now or _utcnow()
    if meeting.status == "scheduled" and _as_utc(meeting.starts_at) > current:
        return False
    if actor.has(permissions.MEETING_MANAGE):
        return True
    return actor.has(permissions.MEETING_READ) and actor.user_id in {
        meeting.chair_user_id,
        meeting.minute_taker_user_id,
    }


def _require_editable_status(meeting: Meeting) -> None:
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status in LOCKED_STATUSES:
        raise MinutesLockedError(meeting.status)


def _require_may_edit(actor: Actor, meeting: Meeting) -> None:
    _require_editable_status(meeting)
    if actor.has(permissions.MEETING_MANAGE):
        return
    if actor.has(permissions.MEETING_WRITE) and actor.user_id in {meeting.organizer_user_id, meeting.chair_user_id}:
        return
    raise PermissionDeniedError(
        permissions.MEETING_MANAGE,
        "Only the organizer, chair, or a meeting manager may edit this meeting.",
    )


def _require_may_take_minutes(actor: Actor, meeting: Meeting) -> None:
    if not actor.has(permissions.MEETING_MANAGE):
        if not (
            actor.has(permissions.MEETING_READ)
            and actor.user_id in {meeting.chair_user_id, meeting.minute_taker_user_id}
        ):
            raise NotMinuteTakerError()
    _require_editable_status(meeting)
    if meeting.status == "scheduled" and _as_utc(meeting.starts_at) > _utcnow():
        raise InvalidStateTransitionError(
            "meeting",
            meeting.status,
            "record attendance or minutes before start time for",
        )


def _promote_to_held_if_scheduled(meeting: Meeting) -> None:
    if meeting.status == "scheduled":
        meeting.status = "held"


async def _load_attendees(session: AsyncSession, meeting_id: uuid.UUID) -> list[MeetingAttendee]:
    return list(
        (
            await session.execute(
                select(MeetingAttendee)
                .where(MeetingAttendee.meeting_id == meeting_id)
                .order_by(MeetingAttendee.created_at.asc(), MeetingAttendee.id.asc())
            )
        )
        .scalars()
        .all()
    )


async def _load_visible_meeting(
    session: AsyncSession, actor: Actor, meeting_id: uuid.UUID
) -> tuple[Meeting, list[MeetingAttendee]]:
    meeting = await get_in_org(
        session, Meeting, meeting_id, actor.organization_id, MeetingNotFoundError(str(meeting_id))
    )
    attendees = await _load_attendees(session, meeting.id)
    if not _can_see(actor, meeting, attendees):
        raise MeetingNotFoundError(str(meeting_id))
    return meeting, attendees


async def _next_meeting_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    year = _utcnow().year
    prefix = f"MTG-{year}-"
    existing_codes = (
        await session.execute(
            select(Meeting.code).where(Meeting.organization_id == org_id, Meeting.code.like(f"{prefix}%"))
        )
    ).scalars().all()
    max_seq = 0
    for code in existing_codes:
        suffix = code[len(prefix) :]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return f"{prefix}{max_seq + 1:04d}"


def _canonical_attendees(
    chair_user_id: uuid.UUID,
    minute_taker_user_id: Optional[uuid.UUID],
    raw_attendees: list[AttendeeInput],
) -> tuple[list[dict], list[dict]]:
    """
    Validate uniqueness, normalize leadership roles (`chair`, `minute_taker`, `member`, `guest`),
    and guarantee that the chair and minute-taker always have attendee rows.
    """
    seen_users: set[uuid.UUID] = set()
    seen_emails: set[str] = set()
    internal_inputs: dict[uuid.UUID, AttendeeInput] = {}
    external_inputs: list[AttendeeInput] = []

    for entry in raw_attendees:
        if entry.user_id is not None:
            if entry.user_id in seen_users:
                raise ValidationFailedError("attendees", f"Duplicate attendee user_id '{entry.user_id}'.")
            seen_users.add(entry.user_id)
            internal_inputs[entry.user_id] = entry
        elif entry.external_email is not None:
            if entry.external_email in seen_emails:
                raise ValidationFailedError("attendees", f"Duplicate external guest email '{entry.external_email}'.")
            seen_emails.add(entry.external_email)
            external_inputs.append(entry)

    internal_rows: list[dict] = []
    ordered_user_ids: list[uuid.UUID] = list(internal_inputs.keys())
    if chair_user_id not in internal_inputs:
        ordered_user_ids.insert(0, chair_user_id)
    if minute_taker_user_id is not None and minute_taker_user_id != chair_user_id and minute_taker_user_id not in internal_inputs:
        ordered_user_ids.insert(1 if chair_user_id in ordered_user_ids else 0, minute_taker_user_id)

    for uid in ordered_user_ids:
        if uid == chair_user_id:
            role = "chair"
        elif minute_taker_user_id is not None and uid == minute_taker_user_id:
            role = "minute_taker"
        else:
            role = "member"
        internal_rows.append({"user_id": uid, "role": role})

    external_rows = [
        {
            "external_name": entry.external_name,
            "external_email": entry.external_email,
            "external_company": entry.external_company,
            "role": "guest",
        }
        for entry in external_inputs
    ]
    return internal_rows, external_rows


async def _apply_attendees(
    session: AsyncSession,
    org_id: uuid.UUID,
    meeting: Meeting,
    raw_attendees: list[AttendeeInput],
) -> list[MeetingAttendee]:
    internal_rows, external_rows = _canonical_attendees(
        meeting.chair_user_id, meeting.minute_taker_user_id, raw_attendees
    )
    existing = await _load_attendees(session, meeting.id)
    by_user = {row.user_id: row for row in existing if row.user_id is not None}
    by_email = {row.external_email: row for row in existing if row.external_email is not None}

    kept_ids: set[uuid.UUID] = set()
    result: list[MeetingAttendee] = []

    for row in internal_rows:
        uid = row["user_id"]
        current = by_user.get(uid)
        if current is not None:
            current.role = row["role"]
            kept_ids.add(current.id)
            result.append(current)
        else:
            created = MeetingAttendee(
                organization_id=org_id,
                meeting_id=meeting.id,
                user_id=uid,
                role=row["role"],
                attendance="invited",
            )
            session.add(created)
            result.append(created)

    for row in external_rows:
        email = row["external_email"]
        current = by_email.get(email)
        if current is not None:
            current.external_name = row["external_name"]
            current.external_company = row["external_company"]
            current.role = "guest"
            kept_ids.add(current.id)
            result.append(current)
        else:
            created = MeetingAttendee(
                organization_id=org_id,
                meeting_id=meeting.id,
                external_name=row["external_name"],
                external_email=email,
                external_company=row["external_company"],
                role="guest",
                attendance="invited",
            )
            session.add(created)
            result.append(created)

    removed_ids = [row.id for row in existing if row.id not in kept_ids]
    if removed_ids:
        linked_actions = (
            await session.execute(
                select(MeetingActionItem).where(MeetingActionItem.owner_attendee_id.in_(removed_ids))
            )
        ).scalars().all()
        for action in linked_actions:
            action.owner_attendee_id = None
        for row in existing:
            if row.id in removed_ids:
                await session.delete(row)

    await session.flush()
    return await _load_attendees(session, meeting.id)


async def _reconcile_leadership_attendees(session: AsyncSession, org_id: uuid.UUID, meeting: Meeting) -> None:
    existing = await _load_attendees(session, meeting.id)
    by_user = {row.user_id: row for row in existing if row.user_id is not None}

    for row in existing:
        if row.user_id is None:
            continue
        if row.user_id == meeting.chair_user_id:
            row.role = "chair"
        elif meeting.minute_taker_user_id is not None and row.user_id == meeting.minute_taker_user_id:
            row.role = "minute_taker"
        elif row.role in ("chair", "minute_taker"):
            row.role = "member"

    if meeting.chair_user_id not in by_user:
        session.add(
            MeetingAttendee(
                organization_id=org_id,
                meeting_id=meeting.id,
                user_id=meeting.chair_user_id,
                role="chair",
                attendance="invited",
            )
        )
    if (
        meeting.minute_taker_user_id is not None
        and meeting.minute_taker_user_id != meeting.chair_user_id
        and meeting.minute_taker_user_id not in by_user
    ):
        session.add(
            MeetingAttendee(
                organization_id=org_id,
                meeting_id=meeting.id,
                user_id=meeting.minute_taker_user_id,
                role="minute_taker",
                attendance="invited",
            )
        )
    await session.flush()


async def _apply_agenda(
    session: AsyncSession,
    org_id: uuid.UUID,
    meeting: Meeting,
    items: list[AgendaItemInput],
) -> list[MeetingAgendaItem]:
    existing = list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == meeting.id)
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    by_id = {item.id: item for item in existing}
    seen_ids: set[uuid.UUID] = set()
    for entry in items:
        if entry.id is not None:
            if entry.id in seen_ids:
                raise ValidationFailedError("items", f"Duplicate agenda item id '{entry.id}'.")
            if entry.id not in by_id:
                raise ValidationFailedError("items", f"Agenda item '{entry.id}' does not belong to this meeting.")
            seen_ids.add(entry.id)

    removed_ids = [item.id for item in existing if item.id not in seen_ids]
    if removed_ids:
        decision_item_ids = set(
            (
                await session.execute(
                    select(MeetingDecision.agenda_item_id).where(MeetingDecision.agenda_item_id.in_(removed_ids))
                )
            )
            .scalars()
            .all()
        )
        action_item_ids = set(
            (
                await session.execute(
                    select(MeetingActionItem.agenda_item_id).where(MeetingActionItem.agenda_item_id.in_(removed_ids))
                )
            )
            .scalars()
            .all()
        )
        blocked_ids = [
            item.id
            for item in existing
            if item.id in removed_ids
            and (
                (item.proceedings is not None and item.proceedings.strip() != "")
                or item.id in decision_item_ids
                or item.id in action_item_ids
            )
        ]
        if blocked_ids:
            raise AgendaItemHasMinutesError(blocked_ids)

    for pos, entry in enumerate(items, start=1):
        if entry.id is not None:
            current = by_id[entry.id]
            current.position = pos
            current.title = entry.title
            current.presenter_user_id = entry.presenter_user_id
            current.duration_minutes = entry.duration_minutes
            current.standing = entry.standing
        else:
            session.add(
                MeetingAgendaItem(
                    organization_id=org_id,
                    meeting_id=meeting.id,
                    position=pos,
                    title=entry.title,
                    presenter_user_id=entry.presenter_user_id,
                    duration_minutes=entry.duration_minutes,
                    standing=entry.standing,
                )
            )

    for item in existing:
        if item.id in removed_ids:
            await session.delete(item)

    await session.flush()
    return list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == meeting.id)
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )


def _series_attendees_json(raw_attendees: list[AttendeeInput]) -> list[dict]:
    serialized: list[dict] = []
    for entry in raw_attendees:
        item = entry.model_dump(exclude_none=True)
        if "user_id" in item:
            item["user_id"] = str(item["user_id"])
        serialized.append(item)
    return serialized


# --- Response builders --------------------------------------------------------


async def _meeting_counts(
    session: AsyncSession, meeting_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, int], dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    if not meeting_ids:
        return {}, {}, {}
    attendee_counts = {
        mid: count
        for mid, count in (
            await session.execute(
                select(MeetingAttendee.meeting_id, func.count(MeetingAttendee.id))
                .where(MeetingAttendee.meeting_id.in_(meeting_ids))
                .group_by(MeetingAttendee.meeting_id)
            )
        ).all()
    }
    action_totals: dict[uuid.UUID, int] = {}
    action_open: dict[uuid.UUID, int] = {}
    rows = (
        await session.execute(
            select(MeetingActionItem.meeting_id, MeetingActionItem.status, func.count(MeetingActionItem.id))
            .where(MeetingActionItem.meeting_id.in_(meeting_ids))
            .group_by(MeetingActionItem.meeting_id, MeetingActionItem.status)
        )
    ).all()
    for mid, item_status, count in rows:
        action_totals[mid] = action_totals.get(mid, 0) + count
        if item_status in ("open", "in_progress"):
            action_open[mid] = action_open.get(mid, 0) + count
    return attendee_counts, action_totals, action_open


async def _summary_response(
    meeting: Meeting,
    users: dict[uuid.UUID, UserRef],
    attendee_count: int,
    action_item_count: int,
    open_action_item_count: int,
) -> MeetingSummaryResponse:
    return MeetingSummaryResponse(
        id=meeting.id,
        code=meeting.code,
        series_id=meeting.series_id,
        title=meeting.title,
        kind=meeting.kind,
        status=meeting.status,
        starts_at=_as_utc(meeting.starts_at),
        ends_at=_as_utc(meeting.ends_at),
        location=meeting.location,
        meeting_link=meeting.meeting_link,
        chair=users[meeting.chair_user_id],
        minute_taker=users.get(meeting.minute_taker_user_id) if meeting.minute_taker_user_id else None,
        organizer=users[meeting.organizer_user_id],
        client_id=meeting.client_id,
        related_type=meeting.related_type,
        related_id=meeting.related_id,
        purpose=meeting.purpose,
        current_minutes_version=meeting.current_minutes_version,
        attendee_count=attendee_count,
        action_item_count=action_item_count,
        open_action_item_count=open_action_item_count,
        created_at=_as_utc(meeting.created_at),
        updated_at=_as_utc(meeting.updated_at),
    )


async def build_meeting_detail(
    session: AsyncSession,
    actor: Actor,
    meeting: Meeting,
    directory: Directory,
    attendees: Optional[list[MeetingAttendee]] = None,
) -> MeetingDetailResponse:
    attendee_rows = attendees if attendees is not None else await _load_attendees(session, meeting.id)
    agenda_rows = list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == meeting.id)
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    decision_rows = list(
        (
            await session.execute(
                select(MeetingDecision)
                .where(MeetingDecision.meeting_id == meeting.id)
                .order_by(MeetingDecision.position.asc(), MeetingDecision.created_at.asc(), MeetingDecision.id.asc())
            )
        )
        .scalars()
        .all()
    )
    action_rows = list(
        (
            await session.execute(
                select(MeetingActionItem)
                .where(MeetingActionItem.meeting_id == meeting.id)
                .order_by(MeetingActionItem.created_at.asc(), MeetingActionItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    minutes_rows = list(
        (
            await session.execute(
                select(MeetingMinutes)
                .where(MeetingMinutes.meeting_id == meeting.id)
                .order_by(MeetingMinutes.version.desc())
            )
        )
        .scalars()
        .all()
    )

    user_ids: list[Optional[uuid.UUID]] = [
        meeting.chair_user_id,
        meeting.minute_taker_user_id,
        meeting.organizer_user_id,
        *(row.user_id for row in attendee_rows),
        *(row.presenter_user_id for row in agenda_rows),
        *(row.owner_user_id for row in action_rows),
        *(row.approved_by for row in minutes_rows),
    ]
    users = await directory.users(user_ids)
    attendee_by_id = {row.id: row for row in attendee_rows}

    attendee_items = [
        MeetingAttendeeResponse(
            id=row.id,
            user_id=row.user_id,
            user=users.get(row.user_id) if row.user_id else None,
            external_name=row.external_name,
            external_email=row.external_email,
            external_company=row.external_company,
            role=row.role,
            attendance=row.attendance,
        )
        for row in attendee_rows
    ]
    agenda_items = [
        MeetingAgendaItemResponse(
            id=row.id,
            position=row.position,
            title=row.title,
            presenter_user_id=row.presenter_user_id,
            presenter=users.get(row.presenter_user_id) if row.presenter_user_id else None,
            duration_minutes=row.duration_minutes,
            standing=row.standing,
            proceedings=row.proceedings,
            carried_from_action_item_id=row.carried_from_action_item_id,
        )
        for row in agenda_rows
    ]
    decision_items = [
        MeetingDecisionResponse(
            id=row.id,
            agenda_item_id=row.agenda_item_id,
            text=row.text,
            position=row.position,
            created_at=_as_utc(row.created_at),
        )
        for row in decision_rows
    ]
    action_items: list[MeetingActionItemResponse] = []
    for row in action_rows:
        owner_ref = users.get(row.owner_user_id) if row.owner_user_id else None
        owner_name = owner_ref.name if owner_ref else None
        if owner_name is None and row.owner_attendee_id and row.owner_attendee_id in attendee_by_id:
            guest = attendee_by_id[row.owner_attendee_id]
            owner_name = guest.external_name or guest.external_email
        action_items.append(
            MeetingActionItemResponse(
                id=row.id,
                meeting_id=row.meeting_id,
                agenda_item_id=row.agenda_item_id,
                decision_id=row.decision_id,
                description=row.description,
                owner_user_id=row.owner_user_id,
                owner=owner_ref,
                owner_attendee_id=row.owner_attendee_id,
                owner_name=owner_name,
                due_on=row.due_on,
                priority=row.priority,
                status=row.status,
                closure_note=row.closure_note,
                delivery_task_id=row.delivery_task_id,
                task_sync=row.task_sync,
                created_at=_as_utc(row.created_at),
            )
        )

    minutes_items = [
        MeetingMinutesVersionResponse(
            id=row.id,
            version=row.version,
            approved_by=row.approved_by,
            approver=users.get(row.approved_by),
            approved_at=_as_utc(row.approved_at),
            document_id=row.document_id,
            reopen_reason=row.reopen_reason,
            sent_at=_as_utc(row.sent_at) if row.sent_at else None,
            sent_to=row.sent_to,
        )
        for row in minutes_rows
    ]

    open_count = sum(1 for item in action_rows if item.status in ("open", "in_progress"))
    return MeetingDetailResponse(
        id=meeting.id,
        code=meeting.code,
        series_id=meeting.series_id,
        title=meeting.title,
        kind=meeting.kind,
        status=meeting.status,
        starts_at=_as_utc(meeting.starts_at),
        ends_at=_as_utc(meeting.ends_at),
        location=meeting.location,
        meeting_link=meeting.meeting_link,
        chair=users[meeting.chair_user_id],
        minute_taker=users.get(meeting.minute_taker_user_id) if meeting.minute_taker_user_id else None,
        organizer=users[meeting.organizer_user_id],
        client_id=meeting.client_id,
        related_type=meeting.related_type,
        related_id=meeting.related_id,
        purpose=meeting.purpose,
        current_minutes_version=meeting.current_minutes_version,
        attendee_count=len(attendee_rows),
        action_item_count=len(action_rows),
        open_action_item_count=open_count,
        created_at=_as_utc(meeting.created_at),
        updated_at=_as_utc(meeting.updated_at),
        cancel_reason=meeting.cancel_reason,
        other_business=meeting.other_business,
        review_note=meeting.review_note,
        history_sync=meeting.history_sync,
        attendees=attendee_items,
        agenda=agenda_items,
        decisions=decision_items,
        action_items=action_items,
        minutes_versions=minutes_items,
        can_edit=_can_edit(actor, meeting),
        can_take_minutes=_can_take_minutes(actor, meeting),
        can_approve=meeting.status == "minutes_review" and actor.user_id == meeting.chair_user_id,
    )


# --- Public service operations (Group A) --------------------------------------


async def list_meetings(
    session: AsyncSession,
    actor: Actor,
    directory: Directory,
    *,
    status: Optional[str] = None,
    kind: Optional[str] = None,
    from_: Optional[str] = None,
    to: Optional[str] = None,
    q: Optional[str] = None,
    series_id: Optional[uuid.UUID] = None,
    related_type: Optional[str] = None,
    related_id: Optional[uuid.UUID] = None,
    client_id: Optional[uuid.UUID] = None,
    mine: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MeetingSummaryResponse]:
    query = select(Meeting).where(Meeting.organization_id == actor.organization_id)

    if not actor.has(permissions.MEETING_MANAGE):
        query = query.where(
            or_(
                Meeting.organizer_user_id == actor.user_id,
                Meeting.chair_user_id == actor.user_id,
                Meeting.minute_taker_user_id == actor.user_id,
                exists(
                    select(1).where(
                        MeetingAttendee.meeting_id == Meeting.id,
                        MeetingAttendee.user_id == actor.user_id,
                    )
                ),
            )
        )

    if status is not None:
        query = query.where(Meeting.status == status)
    if kind is not None:
        query = query.where(Meeting.kind == kind)
    if from_ is not None:
        query = query.where(Meeting.starts_at >= _parse_bound(from_, end_of_day=False))
    if to is not None:
        query = query.where(Meeting.starts_at <= _parse_bound(to, end_of_day=True))
    if q is not None and q.strip():
        pattern = f"%{q.strip()}%"
        query = query.where(
            or_(
                Meeting.title.ilike(pattern),
                Meeting.code.ilike(pattern),
                Meeting.location.ilike(pattern),
                Meeting.purpose.ilike(pattern),
            )
        )
    if series_id is not None:
        query = query.where(Meeting.series_id == series_id)
    if related_type is not None:
        query = query.where(Meeting.related_type == related_type)
    if related_id is not None:
        query = query.where(Meeting.related_id == related_id)
    if client_id is not None:
        query = query.where(Meeting.client_id == client_id)
    if mine == "needs_approval":
        query = query.where(Meeting.status == "minutes_review", Meeting.chair_user_id == actor.user_id)
    elif mine == "action_items":
        query = query.where(
            exists(
                select(1).where(
                    MeetingActionItem.meeting_id == Meeting.id,
                    MeetingActionItem.owner_user_id == actor.user_id,
                )
            )
        )

    offset = 0
    if cursor:
        raw_offset = decode_cursor(cursor).get("offset")
        if isinstance(raw_offset, int) and raw_offset >= 0:
            offset = raw_offset

    rows = list(
        (
            await session.execute(
                query.order_by(Meeting.starts_at.desc(), Meeting.id.desc()).offset(offset).limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor({"offset": offset + limit}) if has_more and rows else None

    users = await directory.users(
        [
            uid
            for row in rows
            for uid in (row.chair_user_id, row.minute_taker_user_id, row.organizer_user_id)
        ]
    )
    att_counts, action_totals, action_open = await _meeting_counts(session, [row.id for row in rows])
    items = [
        await _summary_response(
            row,
            users,
            att_counts.get(row.id, 0),
            action_totals.get(row.id, 0),
            action_open.get(row.id, 0),
        )
        for row in rows
    ]
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def _insert_meeting_with_code(
    session: AsyncSession,
    org_id: uuid.UUID,
    series_id: Optional[uuid.UUID],
    payload: MeetingCreate,
    starts_at_utc: datetime,
    ends_at_utc: datetime,
    organizer_user_id: uuid.UUID,
) -> Meeting:
    for attempt in range(2):
        code = await _next_meeting_code(session, org_id)
        candidate = Meeting(
            organization_id=org_id,
            code=code,
            series_id=series_id,
            title=payload.title,
            kind=payload.kind,
            status="scheduled",
            starts_at=starts_at_utc,
            ends_at=ends_at_utc,
            location=payload.location,
            meeting_link=payload.meeting_link,
            chair_user_id=payload.chair_user_id,
            minute_taker_user_id=payload.minute_taker_user_id,
            organizer_user_id=organizer_user_id,
            client_id=payload.client_id,
            related_type=payload.related_type,
            related_id=payload.related_id,
            purpose=payload.purpose,
            current_minutes_version=0,
        )
        try:
            async with session.begin_nested():
                session.add(candidate)
                await session.flush()
            return candidate
        except IntegrityError:
            if attempt == 1:
                raise
    raise RuntimeError("Meeting creation loop exited unexpectedly.")


def _notification_event_id(event_type: str, meeting_id: uuid.UUID, version_or_stamp: Any) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{event_type}:{meeting_id}:{version_or_stamp}")


def _action_link_key(item_id: uuid.UUID, generation: int = 0) -> str:
    if generation <= 0:
        return f"management.meeting_action:{item_id}"
    return f"management.meeting_action:{item_id}:{generation}"


def _format_local_when(dt: datetime, zone: ZoneInfo) -> str:
    local_dt = to_local(_as_utc(dt), zone)
    return f"{local_dt:%d %b %Y %H:%M} {format_zone_label(local_dt, zone)}"


def _internal_user_ids(attendees: list[MeetingAttendee], *, exclude: Optional[uuid.UUID] = None) -> list[uuid.UUID]:
    return [att.user_id for att in attendees if att.user_id is not None and att.user_id != exclude]


async def _upsert_action_linked_task(
    session: AsyncSession,
    delivery_client: DeliveryClient,
    meeting: Meeting,
    item: MeetingActionItem,
    *,
    decision_map: Optional[dict[uuid.UUID, str]] = None,
    created_by: uuid.UUID,
    zone: Optional[ZoneInfo] = None,
) -> Optional[uuid.UUID]:
    dec_text: Optional[str] = None
    if item.decision_id is not None:
        if decision_map is not None:
            dec_text = decision_map.get(item.decision_id)
        else:
            decision = await session.get(MeetingDecision, item.decision_id)
            dec_text = decision.text if decision is not None else None
    starts_utc = _as_utc(meeting.starts_at)
    local_date = to_local(starts_utc, zone).date() if zone else starts_utc.date()
    date_str = local_date.isoformat()
    desc_parts = [f"Meeting: {meeting.code} - {meeting.title} ({date_str})"]
    if dec_text:
        desc_parts.append(f"Decision: {dec_text}")
    if item.description:
        desc_parts.append(f"Action: {item.description}")
    due_at = datetime.combine(item.due_on, time(23, 59, 59), tzinfo=timezone.utc) if item.due_on else None
    return await delivery_client.upsert_linked_task(
        organization_id=meeting.organization_id,
        link_key=_action_link_key(item.id, item.task_generation),
        title=item.description[:255],
        subject_type="management.meeting",
        subject_id=meeting.id,
        assignee_user_id=item.owner_user_id,
        due_at=due_at,
        description="\n".join(desc_parts),
        priority=item.priority,
        created_by=created_by,
    )


async def _sync_action_items_to_delivery(
    session: AsyncSession,
    meeting: Meeting,
    delivery_client: DeliveryClient,
    *,
    zone: Optional[ZoneInfo] = None,
) -> None:
    action_rows = list(
        (
            await session.execute(
                select(MeetingActionItem)
                .where(MeetingActionItem.meeting_id == meeting.id)
                .order_by(MeetingActionItem.created_at.asc(), MeetingActionItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not action_rows:
        return
    decision_ids = [item.decision_id for item in action_rows if item.decision_id is not None]
    decision_map: dict[uuid.UUID, str] = {}
    if decision_ids:
        decision_map = {
            row.id: row.text
            for row in (
                await session.execute(select(MeetingDecision).where(MeetingDecision.id.in_(decision_ids)))
            )
            .scalars()
            .all()
        }
    for item in action_rows:
        if item.stale_task_link_key:
            try:
                await delivery_client.close_linked_task(
                    organization_id=meeting.organization_id,
                    link_key=item.stale_task_link_key,
                    outcome="cancelled",
                    actor_user_id=meeting.chair_user_id,
                    note=f"Reassigned in meeting minutes {meeting.code}",
                )
            except (ManagementServiceError, httpx.HTTPError) as exc:
                logger.warning(
                    "Failed closing stale linked task %s for action item %s: %s",
                    item.stale_task_link_key,
                    item.id,
                    exc,
                )
                item.task_sync = "failed"
                continue
            item.stale_task_link_key = None

        if item.owner_attendee_id is not None:
            item.task_sync = "not_applicable"
            continue
        if item.owner_user_id is None:
            item.task_sync = "none"
            continue
        if item.delivery_task_id is not None or item.status == "dropped":
            continue
        try:
            task_id = await _upsert_action_linked_task(
                session,
                delivery_client,
                meeting,
                item,
                decision_map=decision_map,
                created_by=meeting.chair_user_id,
                zone=zone,
            )
        except (ManagementServiceError, httpx.HTTPError) as exc:
            logger.warning("Failed syncing action item %s to Delivery: %s", item.id, exc)
            item.task_sync = "failed"
            continue
        if task_id is not None:
            item.delivery_task_id = task_id
            item.task_sync = "created"
        else:
            item.task_sync = "failed"


async def _validate_related_record(
    session: AsyncSession,
    org_id: uuid.UUID,
    related_type: Optional[str],
    related_id: Optional[uuid.UUID],
) -> None:
    if related_type == "management.committee" and related_id is not None:
        committee = await session.get(Committee, related_id)
        if committee is None or committee.organization_id != org_id:
            raise UnknownReferenceError("COMMITTEE_NOT_FOUND", "related_id", "Committee not found.")


async def create_meeting(
    session: AsyncSession,
    actor: Actor,
    payload: MeetingCreate,
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    org_id = actor.organization_id
    starts_at_utc = _as_utc(payload.starts_at)
    ends_at_utc = _as_utc(payload.ends_at)
    zone = await directory.timezone()
    starts_local = to_local(starts_at_utc, zone)

    await _validate_related_record(session, org_id, payload.related_type, payload.related_id)
    # Validate attendees early before creating series or meeting rows.
    _canonical_attendees(payload.chair_user_id, payload.minute_taker_user_id, payload.attendees)

    series_id: Optional[uuid.UUID] = None
    if payload.repeat is not None:
        repeat = payload.repeat
        weekday = (
            repeat.weekday
            if repeat.weekday is not None
            else (starts_local.weekday() if repeat.frequency == "weekly" else None)
        )
        day_of_month = (
            repeat.day_of_month
            if repeat.day_of_month is not None
            else (starts_local.day if repeat.frequency == "monthly" else None)
        )
        series = MeetingSeries(
            organization_id=org_id,
            title=payload.title,
            kind=payload.kind,
            frequency=repeat.frequency,
            interval=repeat.interval,
            weekday=weekday,
            day_of_month=day_of_month,
            ends_on=repeat.ends_on,
            default_chair_user_id=payload.chair_user_id,
            default_minute_taker_user_id=payload.minute_taker_user_id,
            default_attendees=_series_attendees_json(payload.attendees),
            is_active=True,
            created_by=actor.user_id,
        )
        session.add(series)
        await session.flush()
        series_id = series.id

    meeting = await _insert_meeting_with_code(
        session,
        org_id,
        series_id,
        payload,
        starts_at_utc,
        ends_at_utc,
        actor.user_id,
    )

    attendees = await _apply_attendees(session, org_id, meeting, payload.attendees)
    if payload.agenda:
        await _apply_agenda(session, org_id, meeting, payload.agenda)

    if communication_client is not None:
        event_type = "management.meeting.scheduled.v1"
        await communication_client.send_notification(
            organization_id=org_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees, exclude=actor.user_id)},
            data={"meeting_title": meeting.title, "starts_at": _format_local_when(starts_at_utc, zone), "location": meeting.location or "", "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Meeting scheduled: {meeting.title}",
            body=f"{meeting.code} on {_format_local_when(starts_at_utc, zone)}",
            action_url=f"/meetings/{meeting.id}",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, "scheduled"),
        )

    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def get_meeting_detail(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    now = _utcnow()
    if meeting.status == "scheduled" and _as_utc(meeting.starts_at) <= now:
        is_taker = actor.user_id == meeting.minute_taker_user_id or (
            meeting.minute_taker_user_id is None and actor.user_id == meeting.chair_user_id
        )
        if is_taker:
            meeting.status = "held"
            await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def update_meeting(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: MeetingUpdate,
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_edit(actor, meeting)

    old_starts = _as_utc(meeting.starts_at)
    old_ends = _as_utc(meeting.ends_at)
    old_location = meeting.location
    old_link = meeting.meeting_link

    changes = payload.model_dump(exclude_unset=True)
    new_starts = _as_utc(changes["starts_at"]) if changes.get("starts_at") is not None else old_starts
    new_ends = _as_utc(changes["ends_at"]) if changes.get("ends_at") is not None else old_ends
    if new_ends <= new_starts:
        raise ValidationFailedError("ends_at", "ends_at must be after starts_at.")

    new_related_type = changes.get("related_type", meeting.related_type)
    new_related_id = changes.get("related_id", meeting.related_id)
    new_client_id = changes.get("client_id", meeting.client_id)
    if (new_related_type is None) != (new_related_id is None):
        raise ValidationFailedError("related_type", "related_type and related_id must both be set or both cleared.")
    if new_related_type == "revenue.client":
        if new_client_id is None:
            changes["client_id"] = new_related_id
        elif new_client_id != new_related_id:
            raise ValidationFailedError("client_id", "client_id must match related_id when related_type is 'revenue.client'.")
    await _validate_related_record(session, actor.organization_id, new_related_type, new_related_id)

    if "starts_at" in changes and changes["starts_at"] is not None:
        changes["starts_at"] = new_starts
    if "ends_at" in changes and changes["ends_at"] is not None:
        changes["ends_at"] = new_ends

    leadership_changed = (
        "chair_user_id" in changes or "minute_taker_user_id" in changes
    )
    for field_name, value in changes.items():
        setattr(meeting, field_name, value)
    time_or_place_changed = (
        new_starts != old_starts
        or new_ends != old_ends
        or meeting.location != old_location
        or meeting.meeting_link != old_link
    )
    stamp = _utcnow()
    if time_or_place_changed:
        meeting.updated_at = stamp
    await session.flush()

    if leadership_changed:
        await _reconcile_leadership_attendees(session, actor.organization_id, meeting)

    attendees = await _load_attendees(session, meeting.id)
    if time_or_place_changed and communication_client is not None:
        zone = await directory.timezone()
        event_type = "management.meeting.updated.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees, exclude=actor.user_id)},
            data={"meeting_title": meeting.title, "starts_at": _format_local_when(new_starts, zone), "location": meeting.location or "", "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Meeting updated: {meeting.title}",
            body=f"{meeting.code} rescheduled or moved to {_format_local_when(new_starts, zone)}",
            action_url=f"/meetings/{meeting.id}",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, stamp.isoformat()),
        )

    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def cancel_meeting(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: MeetingCancel,
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)

    if not actor.has(permissions.MEETING_MANAGE):
        if not (actor.has(permissions.MEETING_WRITE) and actor.user_id == meeting.organizer_user_id):
            raise PermissionDeniedError(
                permissions.MEETING_MANAGE,
                "Only the organizer or a meeting manager may cancel this meeting.",
            )

    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status in LOCKED_STATUSES:
        raise MinutesLockedError(meeting.status)
    if meeting.status != "scheduled":
        raise InvalidStateTransitionError("meeting", meeting.status, "cancel")

    meeting.status = "cancelled"
    meeting.cancel_reason = payload.reason.strip() if payload.reason and payload.reason.strip() else None
    await session.flush()
    attendees = await _load_attendees(session, meeting.id)
    if communication_client is not None:
        event_type = "management.meeting.cancelled.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees, exclude=actor.user_id)},
            data={"meeting_title": meeting.title, "reason": meeting.cancel_reason or "", "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Meeting cancelled: {meeting.title}",
            body=meeting.cancel_reason or f"{meeting.code} has been cancelled.",
            action_url=f"/meetings/{meeting.id}",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, "cancelled"),
        )
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def set_attendees(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    attendees: list[AttendeeInput],
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_edit(actor, meeting)
    updated = await _apply_attendees(session, actor.organization_id, meeting, attendees)
    return await build_meeting_detail(session, actor, meeting, directory, attendees=updated)


async def set_agenda(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    items: list[AgendaItemInput],
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_edit(actor, meeting)
    await _apply_agenda(session, actor.organization_id, meeting, items)
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


# --- Public service operations (Group B: recording the meeting) -------------


async def _validate_agenda_item_ref(
    session: AsyncSession, meeting_id: uuid.UUID, agenda_item_id: Optional[uuid.UUID]
) -> None:
    if agenda_item_id is None:
        return
    item = await session.get(MeetingAgendaItem, agenda_item_id)
    if item is None or item.meeting_id != meeting_id:
        raise ValidationFailedError("agenda_item_id", "Agenda item does not belong to this meeting.")


async def _validate_decision_ref(
    session: AsyncSession, meeting_id: uuid.UUID, decision_id: Optional[uuid.UUID]
) -> None:
    if decision_id is None:
        return
    decision = await session.get(MeetingDecision, decision_id)
    if decision is None or decision.meeting_id != meeting_id:
        raise ValidationFailedError("decision_id", "Decision does not belong to this meeting.")


async def _resolve_action_owner(
    session: AsyncSession,
    meeting_id: uuid.UUID,
    owner_user_id: Optional[uuid.UUID],
    owner_attendee_id: Optional[uuid.UUID],
    existing_task_sync: str = "none",
) -> tuple[Optional[uuid.UUID], Optional[uuid.UUID], str]:
    if owner_user_id is not None and owner_attendee_id is not None:
        raise ValidationFailedError("owner_attendee_id", "Provide either owner_user_id or owner_attendee_id, not both.")
    if owner_attendee_id is not None:
        attendee = await session.get(MeetingAttendee, owner_attendee_id)
        if attendee is None or attendee.meeting_id != meeting_id:
            raise ValidationFailedError("owner_attendee_id", "Owner attendee does not belong to this meeting.")
        if attendee.user_id is not None:
            return attendee.user_id, None, ("created" if existing_task_sync == "created" else "none")
        return None, attendee.id, "not_applicable"
    if owner_user_id is not None:
        return owner_user_id, None, ("created" if existing_task_sync == "created" else "none")
    return None, None, "none"


async def _action_item_response(
    session: AsyncSession, item: MeetingActionItem, directory: Directory
) -> MeetingActionItemResponse:
    owner_ref = await directory.user(item.owner_user_id) if item.owner_user_id else None
    owner_name = owner_ref.name if owner_ref else None
    if owner_name is None and item.owner_attendee_id is not None:
        guest = await session.get(MeetingAttendee, item.owner_attendee_id)
        if guest is not None:
            owner_name = guest.external_name or guest.external_email
    return MeetingActionItemResponse(
        id=item.id,
        meeting_id=item.meeting_id,
        agenda_item_id=item.agenda_item_id,
        decision_id=item.decision_id,
        description=item.description,
        owner_user_id=item.owner_user_id,
        owner=owner_ref,
        owner_attendee_id=item.owner_attendee_id,
        owner_name=owner_name,
        due_on=item.due_on,
        priority=item.priority,
        status=item.status,
        closure_note=item.closure_note,
        delivery_task_id=item.delivery_task_id,
        task_sync=item.task_sync,
        created_at=_as_utc(item.created_at),
    )


async def set_attendance(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    entries: list[AttendanceItem],
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    by_id = {att.id: att for att in attendees}
    seen_ids: set[uuid.UUID] = set()
    for entry in entries:
        if entry.attendee_id in seen_ids:
            raise ValidationFailedError("attendee_id", f"Duplicate attendee_id '{entry.attendee_id}'.")
        if entry.attendee_id not in by_id:
            raise ValidationFailedError("attendee_id", f"Attendee '{entry.attendee_id}' does not belong to this meeting.")
        seen_ids.add(entry.attendee_id)
        by_id[entry.attendee_id].attendance = entry.attendance

    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def update_agenda_proceedings(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: ProceedingsUpdate,
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    item = await session.get(MeetingAgendaItem, item_id)
    if item is None or item.meeting_id != meeting.id:
        raise MeetingAgendaItemNotFoundError(str(item_id))

    item.proceedings = payload.proceedings
    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def update_other_business(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: OtherBusinessUpdate,
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    meeting.other_business = payload.other_business
    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def create_decision(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: DecisionCreate,
) -> MeetingDecisionResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)
    await _validate_agenda_item_ref(session, meeting.id, payload.agenda_item_id)

    position = payload.position
    if position is None:
        max_pos = (
            await session.execute(
                select(func.max(MeetingDecision.position)).where(MeetingDecision.meeting_id == meeting.id)
            )
        ).scalar_one_or_none()
        position = (max_pos or 0) + 1

    decision = MeetingDecision(
        organization_id=actor.organization_id,
        meeting_id=meeting.id,
        agenda_item_id=payload.agenda_item_id,
        text=payload.text,
        position=position,
    )
    session.add(decision)
    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return MeetingDecisionResponse(
        id=decision.id,
        agenda_item_id=decision.agenda_item_id,
        text=decision.text,
        position=decision.position,
        created_at=_as_utc(decision.created_at),
    )


async def update_decision(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
    payload: DecisionUpdate,
) -> MeetingDecisionResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    decision = await session.get(MeetingDecision, decision_id)
    if decision is None or decision.meeting_id != meeting.id:
        raise MeetingDecisionNotFoundError(str(decision_id))

    changes = payload.model_dump(exclude_unset=True)
    if "agenda_item_id" in changes:
        await _validate_agenda_item_ref(session, meeting.id, changes["agenda_item_id"])
    if "text" in changes and changes["text"] is None:
        raise ValidationFailedError("text", "Decision text cannot be null.")
    if "position" in changes and changes["position"] is None:
        raise ValidationFailedError("position", "Decision position cannot be null.")

    for field_name, value in changes.items():
        setattr(decision, field_name, value)
    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return MeetingDecisionResponse(
        id=decision.id,
        agenda_item_id=decision.agenda_item_id,
        text=decision.text,
        position=decision.position,
        created_at=_as_utc(decision.created_at),
    )


async def delete_decision(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
) -> None:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    decision = await session.get(MeetingDecision, decision_id)
    if decision is None or decision.meeting_id != meeting.id:
        raise MeetingDecisionNotFoundError(str(decision_id))

    linked_actions = (
        await session.execute(
            select(MeetingActionItem).where(MeetingActionItem.decision_id == decision.id)
        )
    ).scalars().all()
    for action in linked_actions:
        action.decision_id = None

    await session.delete(decision)
    _promote_to_held_if_scheduled(meeting)
    await session.flush()


async def create_action_item(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: ActionItemCreate,
    directory: Directory,
) -> MeetingActionItemResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)
    await _validate_agenda_item_ref(session, meeting.id, payload.agenda_item_id)
    await _validate_decision_ref(session, meeting.id, payload.decision_id)

    owner_user_id, owner_attendee_id, task_sync = await _resolve_action_owner(
        session, meeting.id, payload.owner_user_id, payload.owner_attendee_id
    )
    item = MeetingActionItem(
        organization_id=actor.organization_id,
        meeting_id=meeting.id,
        agenda_item_id=payload.agenda_item_id,
        decision_id=payload.decision_id,
        description=payload.description,
        owner_user_id=owner_user_id,
        owner_attendee_id=owner_attendee_id,
        due_on=payload.due_on,
        priority=payload.priority,
        status="open",
        task_sync=task_sync,
    )
    session.add(item)
    _promote_to_held_if_scheduled(meeting)
    await session.flush()
    return await _action_item_response(session, item, directory)


async def update_action_item(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: ActionItemUpdate,
    directory: Directory,
    delivery_client: Optional[DeliveryClient] = None,
) -> MeetingActionItemResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    item = await session.get(MeetingActionItem, item_id)
    if item is None or item.meeting_id != meeting.id:
        raise MeetingActionItemNotFoundError(str(item_id))

    had_delivery_task = item.delivery_task_id is not None
    old_link_key = _action_link_key(item.id, item.task_generation)
    old_owner_user_id = item.owner_user_id
    old_owner_attendee_id = item.owner_attendee_id
    old_due_on = item.due_on

    changes = payload.model_dump(exclude_unset=True)
    if "agenda_item_id" in changes:
        await _validate_agenda_item_ref(session, meeting.id, changes["agenda_item_id"])
    if "decision_id" in changes:
        await _validate_decision_ref(session, meeting.id, changes["decision_id"])
    if "description" in changes and changes["description"] is None:
        raise ValidationFailedError("description", "Description cannot be null.")
    if "priority" in changes and changes["priority"] is None:
        raise ValidationFailedError("priority", "Priority cannot be null.")
    if "status" in changes and changes["status"] is None:
        raise ValidationFailedError("status", "Status cannot be null.")

    if "owner_user_id" in changes or "owner_attendee_id" in changes:
        next_user = (
            changes["owner_user_id"]
            if "owner_user_id" in changes
            else (None if changes.get("owner_attendee_id") is not None else item.owner_user_id)
        )
        next_att = (
            changes["owner_attendee_id"]
            if "owner_attendee_id" in changes
            else (None if changes.get("owner_user_id") is not None else item.owner_attendee_id)
        )
        resolved_user, resolved_att, task_sync = await _resolve_action_owner(
            session, meeting.id, next_user, next_att, existing_task_sync=item.task_sync
        )
        changes["owner_user_id"] = resolved_user
        changes["owner_attendee_id"] = resolved_att
        item.task_sync = task_sync

    for field_name, value in changes.items():
        setattr(item, field_name, value)
    _promote_to_held_if_scheduled(meeting)

    owner_or_due_changed = (
        item.owner_user_id != old_owner_user_id
        or item.owner_attendee_id != old_owner_attendee_id
        or item.due_on != old_due_on
    )
    if had_delivery_task and owner_or_due_changed:
        item.task_generation += 1
        item.delivery_task_id = None
        target_sync = "not_applicable" if item.owner_attendee_id is not None else "none"
        if delivery_client is not None:
            try:
                await delivery_client.close_linked_task(
                    organization_id=actor.organization_id,
                    link_key=old_link_key,
                    outcome="cancelled",
                    actor_user_id=actor.user_id,
                    note=f"Reassigned in meeting minutes {meeting.code}",
                )
            except (ManagementServiceError, httpx.HTTPError) as exc:
                logger.warning("Failed closing old linked task %s for action item %s: %s", old_link_key, item.id, exc)
                item.stale_task_link_key = old_link_key
                item.task_sync = "failed"
            else:
                item.stale_task_link_key = None
                item.task_sync = target_sync
        else:
            item.stale_task_link_key = old_link_key
            item.task_sync = "failed"

    await session.flush()
    return await _action_item_response(session, item, directory)


async def delete_action_item(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    delivery_client: Optional[DeliveryClient] = None,
) -> None:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)

    item = await session.get(MeetingActionItem, item_id)
    if item is None or item.meeting_id != meeting.id:
        raise MeetingActionItemNotFoundError(str(item_id))

    keys_to_close: list[str] = []
    if item.stale_task_link_key:
        keys_to_close.append(item.stale_task_link_key)
    if item.delivery_task_id is not None:
        current_key = _action_link_key(item.id, item.task_generation)
        if current_key not in keys_to_close:
            keys_to_close.append(current_key)

    await session.delete(item)
    _promote_to_held_if_scheduled(meeting)
    await session.flush()

    if delivery_client is not None:
        for link_key in keys_to_close:
            try:
                await delivery_client.close_linked_task(
                    organization_id=actor.organization_id,
                    link_key=link_key,
                    outcome="cancelled",
                    actor_user_id=actor.user_id,
                    note=f"Action item deleted from reopened meeting {meeting.code}",
                )
            except (ManagementServiceError, httpx.HTTPError) as exc:
                logger.warning("Failed closing linked task %s for deleted action item %s: %s", link_key, item_id, exc)


async def update_own_action_item(
    session: AsyncSession,
    actor: Actor,
    item_id: uuid.UUID,
    payload: ActionItemOwnerUpdate,
    directory: Directory,
) -> MeetingActionItemResponse:
    item = await get_in_org(
        session,
        MeetingActionItem,
        item_id,
        actor.organization_id,
        MeetingActionItemNotFoundError(str(item_id)),
    )
    meeting = await get_in_org(
        session,
        Meeting,
        item.meeting_id,
        actor.organization_id,
        MeetingActionItemNotFoundError(str(item_id)),
    )
    attendees = await _load_attendees(session, meeting.id)
    if item.owner_user_id != actor.user_id and not _can_see(actor, meeting, attendees):
        raise MeetingActionItemNotFoundError(str(item_id))

    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status == "minutes_review":
        raise MinutesLockedError(meeting.status)
    if item.owner_user_id != actor.user_id:
        raise PermissionDeniedError(
            permissions.MEETING_MANAGE,
            "Only the action item's owner may update its progress.",
        )

    changes = payload.model_dump(exclude_unset=True)
    if "status" in changes and changes["status"] is None:
        raise ValidationFailedError("status", "Status cannot be null.")
    for field_name, value in changes.items():
        setattr(item, field_name, value)
    await session.flush()
    return await _action_item_response(session, item, directory)


async def _action_item_summary_rows(
    session: AsyncSession,
    rows: list[tuple[MeetingActionItem, Meeting]],
    directory: Directory,
) -> list[MeetingActionItemSummaryResponse]:
    users = await directory.users([item.owner_user_id for item, _ in rows])
    attendee_ids = [item.owner_attendee_id for item, _ in rows if item.owner_attendee_id is not None]
    guests: dict[uuid.UUID, MeetingAttendee] = {}
    if attendee_ids:
        guests = {
            row.id: row
            for row in (
                await session.execute(select(MeetingAttendee).where(MeetingAttendee.id.in_(attendee_ids)))
            )
            .scalars()
            .all()
        }

    items: list[MeetingActionItemSummaryResponse] = []
    for item, meeting in rows:
        owner_ref = users.get(item.owner_user_id) if item.owner_user_id else None
        owner_name = owner_ref.name if owner_ref else None
        if owner_name is None and item.owner_attendee_id and item.owner_attendee_id in guests:
            guest = guests[item.owner_attendee_id]
            owner_name = guest.external_name or guest.external_email
        items.append(
            MeetingActionItemSummaryResponse(
                id=item.id,
                meeting_id=item.meeting_id,
                agenda_item_id=item.agenda_item_id,
                decision_id=item.decision_id,
                description=item.description,
                owner_user_id=item.owner_user_id,
                owner=owner_ref,
                owner_attendee_id=item.owner_attendee_id,
                owner_name=owner_name,
                due_on=item.due_on,
                priority=item.priority,
                status=item.status,
                closure_note=item.closure_note,
                delivery_task_id=item.delivery_task_id,
                task_sync=item.task_sync,
                created_at=_as_utc(item.created_at),
                meeting_code=meeting.code,
                meeting_title=meeting.title,
                meeting_status=meeting.status,
                meeting_starts_at=_as_utc(meeting.starts_at),
            )
        )
    return items


async def list_action_items(
    session: AsyncSession,
    actor: Actor,
    directory: Directory,
    *,
    mine: bool = False,
    status: Optional[str] = None,
    meeting_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MeetingActionItemSummaryResponse]:
    query = (
        select(MeetingActionItem, Meeting)
        .join(Meeting, Meeting.id == MeetingActionItem.meeting_id)
        .where(
            MeetingActionItem.organization_id == actor.organization_id,
            Meeting.organization_id == actor.organization_id,
            Meeting.status != "cancelled",
        )
    )
    if mine:
        query = query.where(MeetingActionItem.owner_user_id == actor.user_id)
    elif not actor.has(permissions.MEETING_MANAGE):
        query = query.where(
            or_(
                MeetingActionItem.owner_user_id == actor.user_id,
                Meeting.organizer_user_id == actor.user_id,
                Meeting.chair_user_id == actor.user_id,
                Meeting.minute_taker_user_id == actor.user_id,
                exists(
                    select(1).where(
                        MeetingAttendee.meeting_id == Meeting.id,
                        MeetingAttendee.user_id == actor.user_id,
                    )
                ),
            )
        )

    if status is not None:
        query = query.where(MeetingActionItem.status == status)
    if meeting_id is not None:
        query = query.where(MeetingActionItem.meeting_id == meeting_id)

    offset = 0
    if cursor:
        raw_offset = decode_cursor(cursor).get("offset")
        if isinstance(raw_offset, int) and raw_offset >= 0:
            offset = raw_offset

    rows = (
        await session.execute(
            query.order_by(MeetingActionItem.created_at.desc(), MeetingActionItem.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor({"offset": offset + limit}) if has_more and rows else None
    items = await _action_item_summary_rows(session, [(item, m) for item, m in rows], directory)
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


# --- Minutes flow, snapshot & PDF (Group C + subject-access) -----------------


def _action_owner_name(
    item: MeetingActionItem,
    users: dict[uuid.UUID, UserRef],
    attendee_by_id: dict[uuid.UUID, MeetingAttendee],
    *,
    fallback_internal: Optional[str] = None,
) -> Optional[str]:
    if item.owner_user_id is not None:
        ref = users.get(item.owner_user_id)
        return ref.name if ref and ref.name else fallback_internal
    if item.owner_attendee_id and item.owner_attendee_id in attendee_by_id:
        guest = attendee_by_id[item.owner_attendee_id]
        return guest.external_name or guest.external_email
    return None


async def _load_matters_arising_rows(
    session: AsyncSession, meeting: Meeting
) -> list[tuple[MeetingActionItem, Meeting]]:
    if meeting.series_id is None:
        return []
    current_start = _as_utc(meeting.starts_at)
    current_created = _as_utc(meeting.created_at)
    rows = (
        await session.execute(
            select(MeetingActionItem, Meeting)
            .join(Meeting, Meeting.id == MeetingActionItem.meeting_id)
            .where(
                Meeting.organization_id == meeting.organization_id,
                Meeting.series_id == meeting.series_id,
                Meeting.status != "cancelled",
                Meeting.id != meeting.id,
                MeetingActionItem.status.in_(("open", "in_progress")),
                or_(
                    Meeting.starts_at < current_start,
                    (Meeting.starts_at == current_start) & (Meeting.created_at < current_created),
                ),
            )
            .order_by(Meeting.starts_at.asc(), MeetingActionItem.created_at.asc(), MeetingActionItem.id.asc())
        )
    ).all()
    return [(item, prior) for item, prior in rows]


async def _build_minutes_snapshot(
    session: AsyncSession,
    meeting: Meeting,
    directory: Directory,
    *,
    attendees: Optional[list[MeetingAttendee]] = None,
    version: Optional[int] = None,
    approved_by_user_id: Optional[uuid.UUID] = None,
    approved_at: Optional[datetime] = None,
    require_directory: bool = False,
) -> dict[str, Any]:
    attendee_rows = attendees if attendees is not None else await _load_attendees(session, meeting.id)
    agenda_rows = list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == meeting.id)
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    decision_rows = list(
        (
            await session.execute(
                select(MeetingDecision)
                .where(MeetingDecision.meeting_id == meeting.id)
                .order_by(MeetingDecision.position.asc(), MeetingDecision.created_at.asc(), MeetingDecision.id.asc())
            )
        )
        .scalars()
        .all()
    )
    action_rows = list(
        (
            await session.execute(
                select(MeetingActionItem)
                .where(MeetingActionItem.meeting_id == meeting.id)
                .order_by(MeetingActionItem.created_at.asc(), MeetingActionItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    matters_rows = await _load_matters_arising_rows(session, meeting)
    prior_attendee_ids = [
        item.owner_attendee_id for item, _ in matters_rows if item.owner_attendee_id is not None
    ]
    prior_attendees: dict[uuid.UUID, MeetingAttendee] = {}
    if prior_attendee_ids:
        prior_attendees = {
            row.id: row
            for row in (
                await session.execute(select(MeetingAttendee).where(MeetingAttendee.id.in_(prior_attendee_ids)))
            )
            .scalars()
            .all()
        }

    user_ids: list[Optional[uuid.UUID]] = [
        meeting.chair_user_id,
        meeting.minute_taker_user_id,
        meeting.organizer_user_id,
        approved_by_user_id,
        *(row.user_id for row in attendee_rows),
        *(row.presenter_user_id for row in agenda_rows),
        *(row.owner_user_id for row in action_rows),
        *(item.owner_user_id for item, _ in matters_rows),
    ]
    users = await directory.users(user_ids)
    if require_directory and directory.unavailable:
        raise PeopleDirectoryUnavailableError()
    zone = await directory.timezone()
    fallback_name = FORMER_MEMBER if not directory.unavailable else None
    attendee_by_id = {row.id: row for row in attendee_rows}

    def user_json(uid: Optional[uuid.UUID]) -> Optional[dict[str, str]]:
        if uid is None:
            return None
        ref = users.get(uid)
        display = ref.name if ref and ref.name else (fallback_name or str(uid))
        return {"id": str(uid), "name": display}

    return {
        "version": version,
        "timezone": zone.key or str(zone),
        "approved_by": user_json(approved_by_user_id),
        "approved_at": _as_utc(approved_at).isoformat() if approved_at else None,
        "meeting": {
            "id": str(meeting.id),
            "code": meeting.code,
            "title": meeting.title,
            "kind": meeting.kind,
            "starts_at": _as_utc(meeting.starts_at).isoformat(),
            "ends_at": _as_utc(meeting.ends_at).isoformat(),
            "location": meeting.location,
            "meeting_link": meeting.meeting_link,
            "chair": user_json(meeting.chair_user_id),
            "minute_taker": user_json(meeting.minute_taker_user_id),
            "organizer": user_json(meeting.organizer_user_id),
            "purpose": meeting.purpose,
            "other_business": meeting.other_business,
        },
        "attendees": [
            {
                "id": str(row.id),
                "user_id": str(row.user_id) if row.user_id else None,
                "name": (
                    users[row.user_id].name
                    if row.user_id and row.user_id in users and users[row.user_id].name
                    else (fallback_name if row.user_id else None)
                ),
                "external_name": row.external_name,
                "external_email": row.external_email,
                "external_company": row.external_company,
                "role": row.role,
                "attendance": row.attendance,
            }
            for row in attendee_rows
        ],
        "matters_arising": [
            {
                "id": str(item.id),
                "meeting_id": str(prior.id),
                "meeting_code": prior.code,
                "meeting_title": prior.title,
                "meeting_starts_at": _as_utc(prior.starts_at).isoformat(),
                "description": item.description,
                "owner_user_id": str(item.owner_user_id) if item.owner_user_id else None,
                "owner_attendee_id": str(item.owner_attendee_id) if item.owner_attendee_id else None,
                "owner_name": _action_owner_name(item, users, prior_attendees, fallback_internal=fallback_name),
                "due_on": item.due_on.isoformat() if item.due_on else None,
                "priority": item.priority,
                "status": item.status,
            }
            for item, prior in matters_rows
        ],
        "agenda": [
            {
                "id": str(row.id),
                "position": row.position,
                "title": row.title,
                "presenter_user_id": str(row.presenter_user_id) if row.presenter_user_id else None,
                "presenter": user_json(row.presenter_user_id),
                "duration_minutes": row.duration_minutes,
                "standing": row.standing,
                "proceedings": row.proceedings,
            }
            for row in agenda_rows
        ],
        "decisions": [
            {
                "id": str(row.id),
                "agenda_item_id": str(row.agenda_item_id) if row.agenda_item_id else None,
                "text": row.text,
                "position": row.position,
            }
            for row in decision_rows
        ],
        "action_items": [
            {
                "id": str(row.id),
                "agenda_item_id": str(row.agenda_item_id) if row.agenda_item_id else None,
                "decision_id": str(row.decision_id) if row.decision_id else None,
                "description": row.description,
                "owner_user_id": str(row.owner_user_id) if row.owner_user_id else None,
                "owner_attendee_id": str(row.owner_attendee_id) if row.owner_attendee_id else None,
                "owner_name": _action_owner_name(row, users, attendee_by_id, fallback_internal=fallback_name),
                "due_on": row.due_on.isoformat() if row.due_on else None,
                "priority": row.priority,
                "status": row.status,
            }
            for row in action_rows
        ],
    }


async def _latest_document_id(session: AsyncSession, meeting_id: uuid.UUID) -> Optional[uuid.UUID]:
    return (
        await session.execute(
            select(MeetingMinutes.document_id)
            .where(MeetingMinutes.meeting_id == meeting_id, MeetingMinutes.document_id.is_not(None))
            .order_by(MeetingMinutes.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _snapshot_generated_date(snapshot: dict[str, Any], approved_at: datetime) -> date:
    zone = zone_named(snapshot.get("timezone"))
    return to_local(_as_utc(approved_at), zone).date()


async def _store_minutes_document(
    documents_client: DocumentsClient,
    *,
    organization_id: uuid.UUID,
    meeting: Meeting,
    version: int,
    snapshot: dict[str, Any],
    approved_at: datetime,
    existing_doc_id: Optional[uuid.UUID],
) -> uuid.UUID:
    html = minutes_pdf.minutes_html(
        snapshot,
        draft=False,
        generated_on=_snapshot_generated_date(snapshot, approved_at),
    )
    pdf_bytes = await minutes_pdf.to_pdf(html)
    return await documents_client.store_service_document(
        organization_id=organization_id,
        owner_user_id=meeting.chair_user_id,
        file_name=f"{meeting.code}-minutes-v{version}.pdf",
        content=pdf_bytes,
        title=f"{meeting.code} Minutes v{version} - {meeting.title}",
        subject_type="management.meeting",
        subject_id=meeting.id,
        category_code="report",
        document_id=existing_doc_id,
        change_note=f"Minutes v{version} approved",
    )


async def preview_minutes_pdf(
    session: AsyncSession, actor: Actor, meeting_id: uuid.UUID, directory: Directory
) -> tuple[bytes, str]:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    snapshot = await _build_minutes_snapshot(session, meeting, directory, attendees=attendees)
    html = minutes_pdf.minutes_html(snapshot, draft=True)
    pdf_bytes = await minutes_pdf.to_pdf(html)
    return pdf_bytes, f"{meeting.code}-minutes-draft.pdf"


async def submit_minutes(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
    *,
    allow_empty: bool = False,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_take_minutes(actor, meeting)
    agenda_rows = list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == meeting.id)
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    missing_attendance = not any(att.attendance == "present" for att in attendees)
    missing_agenda_items = [
        {"id": str(item.id), "title": item.title}
        for item in agenda_rows
        if not (item.proceedings and item.proceedings.strip())
    ]
    if missing_attendance or (missing_agenda_items and not allow_empty):
        raise MinutesIncompleteError(
            missing_attendance=missing_attendance,
            missing_agenda_items=[] if allow_empty else missing_agenda_items,
        )
    stamp = _utcnow()
    meeting.status = "minutes_review"
    meeting.review_note = None
    meeting.updated_at = stamp
    await session.flush()

    if communication_client is not None:
        event_type = "management.meeting.minutes_submitted.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"owner": [meeting.chair_user_id]},
            data={"meeting_title": meeting.title, "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}?tab=minutes"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Minutes submitted for review: {meeting.title}",
            body=f"{meeting.code} minutes are ready for chair review.",
            action_url=f"/meetings/{meeting.id}?tab=minutes",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(
                event_type, meeting.id, f"v{meeting.current_minutes_version}:{stamp.isoformat()}"
            ),
        )

    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


SALES_HISTORY_RELATED_TYPES = frozenset(
    {"revenue.client", "revenue.lead", "revenue.opportunity", "revenue.contract"}
)


def _history_targets(meeting: Meeting) -> list[tuple[str, uuid.UUID]]:
    # One target per meeting: sales-linked meetings log only on that record (history chains read
    # across links), while non-sales or unlinked meetings with a customer log on the customer.
    if meeting.related_type in SALES_HISTORY_RELATED_TYPES and meeting.related_id is not None:
        return [(meeting.related_type, meeting.related_id)]
    if meeting.client_id is not None:
        return [("revenue.client", meeting.client_id)]
    return []


def _history_summary(meeting: Meeting, version: int, snapshot: dict[str, Any]) -> str:
    lines = [f"Minutes v{version} approved: {meeting.title}"]
    for d in (snapshot.get("decisions") or [])[:5]:
        text = (d.get("text") or "").strip()
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)[:2000]


async def _sync_meeting_history(
    meeting: Meeting,
    *,
    version: int,
    snapshot: dict[str, Any],
    revenue_client: Optional[RevenueActivityClient],
) -> None:
    targets = _history_targets(meeting)
    if not targets:
        meeting.history_sync = "none"
        return
    if revenue_client is None:
        meeting.history_sync = "failed"
        return
    summary = _history_summary(meeting, version, snapshot)
    outcome = f"Minutes v{version} approved"
    occurred_at = _as_utc(meeting.starts_at)
    try:
        for subject_type, subject_id in targets:
            await revenue_client.log_meeting_activity(
                organization_id=meeting.organization_id,
                subject_type=subject_type,
                subject_id=subject_id,
                meeting_id=meeting.id,
                occurred_at=occurred_at,
                summary=summary,
                owner_user_id=meeting.chair_user_id,
                outcome=outcome,
            )
        meeting.history_sync = "done"
    except (ManagementServiceError, httpx.HTTPError) as exc:
        logger.warning("Failed syncing approved minutes to Revenue for %s v%s: %s", meeting.id, version, exc)
        meeting.history_sync = "failed"


async def approve_minutes(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
    documents_client: DocumentsClient,
    communication_client: Optional[CommunicationClient] = None,
    delivery_client: Optional[DeliveryClient] = None,
    revenue_client: Optional[RevenueActivityClient] = None,
) -> MinutesActionResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if actor.user_id != meeting.chair_user_id:
        raise NotChairError()
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status != "minutes_review":
        raise InvalidStateTransitionError("meeting", meeting.status, "approve minutes for")

    next_version = meeting.current_minutes_version + 1
    approved_at = _utcnow()
    prev_doc_id = await _latest_document_id(session, meeting.id)
    snapshot = await _build_minutes_snapshot(
        session,
        meeting,
        directory,
        attendees=attendees,
        version=next_version,
        approved_by_user_id=actor.user_id,
        approved_at=approved_at,
        require_directory=True,
    )
    zone = zone_named(snapshot.get("timezone"))
    minutes = MeetingMinutes(
        organization_id=actor.organization_id,
        meeting_id=meeting.id,
        version=next_version,
        snapshot=snapshot,
        approved_by=actor.user_id,
        approved_at=approved_at,
    )
    session.add(minutes)
    meeting.status = "approved"
    meeting.current_minutes_version = next_version
    meeting.review_note = None
    await session.flush()

    pdf_stored = False
    try:
        minutes.document_id = await _store_minutes_document(
            documents_client,
            organization_id=actor.organization_id,
            meeting=meeting,
            version=next_version,
            snapshot=snapshot,
            approved_at=approved_at,
            existing_doc_id=prev_doc_id,
        )
        await session.flush()
        pdf_stored = True
    except (ManagementServiceError, httpx.HTTPError, OSError) as exc:
        logger.warning("Failed storing minutes PDF in Documents for %s v%s: %s", meeting.id, next_version, exc)

    if delivery_client is not None:
        await _sync_action_items_to_delivery(session, meeting, delivery_client, zone=zone)
        await session.flush()

    await _sync_meeting_history(
        meeting,
        version=next_version,
        snapshot=snapshot,
        revenue_client=revenue_client,
    )
    await session.flush()

    if communication_client is not None:
        event_type = "management.meeting.minutes_approved.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees)},
            data={"meeting_title": meeting.title, "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}?tab=minutes"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Minutes approved: {meeting.title}",
            body=f"{meeting.code} minutes (v{next_version}) were approved.",
            action_url=f"/meetings/{meeting.id}?tab=minutes",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, next_version),
        )

    detail = await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)
    return MinutesActionResponse(**detail.model_dump(), pdf_stored=pdf_stored)


async def send_back_minutes(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: MinutesSendBack,
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if actor.user_id != meeting.chair_user_id:
        raise NotChairError()
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status != "minutes_review":
        raise InvalidStateTransitionError("meeting", meeting.status, "send back minutes for")
    stamp = _utcnow()
    meeting.status = "held"
    meeting.review_note = payload.note
    meeting.updated_at = stamp
    await session.flush()

    if communication_client is not None and meeting.minute_taker_user_id is not None:
        event_type = "management.meeting.minutes_sent_back.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"assignee": [meeting.minute_taker_user_id]},
            data={"meeting_title": meeting.title, "note": payload.note, "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}?tab=minutes"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Minutes sent back: {meeting.title}",
            body=payload.note,
            action_url=f"/meetings/{meeting.id}?tab=minutes",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, stamp.isoformat()),
        )

    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def reopen_minutes(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: MinutesReopen,
    directory: Directory,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if actor.user_id != meeting.chair_user_id:
        raise NotChairError()
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status != "approved":
        raise InvalidStateTransitionError("meeting", meeting.status, "reopen minutes for")

    latest = (
        await session.execute(
            select(MeetingMinutes)
            .where(MeetingMinutes.meeting_id == meeting.id, MeetingMinutes.version == meeting.current_minutes_version)
        )
    ).scalar_one_or_none()
    if latest is not None:
        latest.reopen_reason = payload.reason

    meeting.status = "held"
    meeting.review_note = None
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def get_version_minutes_pdf(
    session: AsyncSession, actor: Actor, meeting_id: uuid.UUID, version: int
) -> tuple[bytes, str]:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    minutes = (
        await session.execute(
            select(MeetingMinutes).where(MeetingMinutes.meeting_id == meeting.id, MeetingMinutes.version == version)
        )
    ).scalar_one_or_none()
    if minutes is None:
        raise MeetingMinutesNotFoundError(str(version))
    html = minutes_pdf.minutes_html(
        minutes.snapshot,
        draft=False,
        generated_on=_snapshot_generated_date(minutes.snapshot, minutes.approved_at),
    )
    pdf_bytes = await minutes_pdf.to_pdf(html)
    return pdf_bytes, f"{meeting.code}-minutes-v{version}.pdf"


async def store_version_pdf(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    version: int,
    directory: Directory,
    documents_client: DocumentsClient,
) -> MinutesActionResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if not actor.has(permissions.MEETING_MANAGE) and actor.user_id != meeting.chair_user_id:
        raise NotChairError()
    minutes = (
        await session.execute(
            select(MeetingMinutes).where(MeetingMinutes.meeting_id == meeting.id, MeetingMinutes.version == version)
        )
    ).scalar_one_or_none()
    if minutes is None:
        raise MeetingMinutesNotFoundError(str(version))

    existing_doc_id = minutes.document_id or await _latest_document_id(session, meeting.id)
    minutes.document_id = await _store_minutes_document(
        documents_client,
        organization_id=actor.organization_id,
        meeting=meeting,
        version=version,
        snapshot=minutes.snapshot,
        approved_at=minutes.approved_at,
        existing_doc_id=existing_doc_id,
    )
    await session.flush()
    detail = await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)
    return MinutesActionResponse(**detail.model_dump(), pdf_stored=True)


async def send_minutes_email(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    version: int,
    extra_emails: list[str],
    directory: Directory,
    communication_client: CommunicationClient,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if actor.user_id not in {meeting.chair_user_id, meeting.organizer_user_id}:
        raise PermissionDeniedError(
            permissions.MEETING_WRITE,
            "Only the meeting chair or organizer may email approved minutes.",
        )
    minutes = (
        await session.execute(
            select(MeetingMinutes).where(MeetingMinutes.meeting_id == meeting.id, MeetingMinutes.version == version)
        )
    ).scalar_one_or_none()
    if minutes is None:
        raise MeetingMinutesNotFoundError(str(version))

    sender = await communication_client.email_sender(organization_id=actor.organization_id, user_id=actor.user_id)
    if not sender.get("enabled"):
        raise EmailNotConfiguredError()

    recipients: list[str] = []
    seen: set[str] = set()
    for att in attendees:
        if att.external_email:
            addr = att.external_email.strip().lower()
            if addr and addr not in seen:
                seen.add(addr)
                recipients.append(addr)
    for addr in extra_emails:
        cleaned = addr.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            recipients.append(cleaned)
    if not recipients:
        raise ValidationFailedError("extra_emails", "No external guests or recipient emails specified.")

    html = minutes_pdf.minutes_html(
        minutes.snapshot,
        draft=False,
        generated_on=_snapshot_generated_date(minutes.snapshot, minutes.approved_at),
    )
    pdf_bytes = await minutes_pdf.to_pdf(html)
    zone = zone_named(minutes.snapshot.get("timezone"))
    date_label = f"{to_local(_as_utc(meeting.starts_at), zone):%d %b %Y}"
    await communication_client.send_email(
        organization_id=actor.organization_id,
        user_id=actor.user_id,
        to=recipients,
        subject=f"Minutes: {meeting.title} ({date_label})",
        text=(
            f"Please find attached the approved minutes (version {version}) for "
            f"{meeting.code}: {meeting.title} ({date_label}).\n"
        ),
        attachments=[
            {
                "file_name": f"{meeting.code}-minutes-v{version}.pdf",
                "mime_type": "application/pdf",
                "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        ],
    )
    minutes.sent_at = _utcnow()
    minutes.sent_to = recipients
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def sync_action_items_tasks(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
    delivery_client: DeliveryClient,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if not actor.has(permissions.MEETING_MANAGE) and actor.user_id not in {
        meeting.chair_user_id,
        meeting.minute_taker_user_id,
    }:
        raise PermissionDeniedError(
            permissions.MEETING_MANAGE,
            "Only the chair, minute-taker, or a meeting manager may sync action items to Delivery.",
        )
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status != "approved":
        raise InvalidStateTransitionError("meeting", meeting.status, "sync action items for")

    zone = await directory.timezone()
    await _sync_action_items_to_delivery(session, meeting, delivery_client, zone=zone)
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def sync_meeting_history(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
    revenue_client: RevenueActivityClient,
) -> MeetingDetailResponse:
    meeting, attendees = await _load_visible_meeting(session, actor, meeting_id)
    if not actor.has(permissions.MEETING_MANAGE) and actor.user_id not in {
        meeting.chair_user_id,
        meeting.minute_taker_user_id,
    }:
        raise PermissionDeniedError(
            permissions.MEETING_MANAGE,
            "Only the chair, minute-taker, or a meeting manager may sync minutes to customer history.",
        )
    if meeting.status == "cancelled":
        raise MeetingCancelledError()
    if meeting.status != "approved" or meeting.current_minutes_version <= 0:
        raise InvalidStateTransitionError("meeting", meeting.status, "sync history for")

    minutes = (
        await session.execute(
            select(MeetingMinutes).where(
                MeetingMinutes.meeting_id == meeting.id,
                MeetingMinutes.version == meeting.current_minutes_version,
            )
        )
    ).scalar_one_or_none()
    if minutes is None:
        raise MeetingMinutesNotFoundError(str(meeting.current_minutes_version))

    await _sync_meeting_history(
        meeting,
        version=minutes.version,
        snapshot=minutes.snapshot,
        revenue_client=revenue_client,
    )
    await session.flush()
    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def check_subject_access(
    session: AsyncSession,
    actor: Actor,
    subject_type: str,
    subject_id: uuid.UUID,
    action: str,
) -> SubjectAccessResponse:
    if subject_type != "management.meeting":
        raise SubjectNotFoundError(subject_type)
    meeting, attendees = await _load_visible_meeting(session, actor, subject_id)
    if action == "attach":
        if not actor.has(permissions.MEETING_MANAGE) and not (
            actor.has(permissions.MEETING_WRITE)
            and actor.user_id in {meeting.organizer_user_id, meeting.chair_user_id}
        ):
            raise PermissionDeniedError(
                permissions.MEETING_MANAGE,
                "Only the organizer, chair, or a meeting manager may attach files to this meeting.",
            )
        if meeting.status == "cancelled" or meeting.status in LOCKED_STATUSES:
            raise SubjectLockedError("management.meeting", meeting.status)
    return SubjectAccessResponse(
        type="management.meeting",
        id=meeting.id,
        organization_id=meeting.organization_id,
        label=f"{meeting.code}: {meeting.title}",
    )


# --- Recurring series & matters arising (Group D) ----------------------------


def _next_occurrence_window(
    series: MeetingSeries, prev_meeting: Meeting, zone: ZoneInfo
) -> tuple[datetime, datetime]:
    prev_start_utc = _as_utc(prev_meeting.starts_at)
    prev_end_utc = _as_utc(prev_meeting.ends_at)
    duration = prev_end_utc - prev_start_utc
    prev_start_local = to_local(prev_start_utc, zone)
    prev_date = prev_start_local.date()

    if series.frequency == "weekly":
        target_weekday = series.weekday if series.weekday is not None else prev_date.weekday()
        week_start = prev_date - timedelta(days=prev_date.weekday())
        next_date = week_start + timedelta(weeks=series.interval, days=target_weekday)
    elif series.frequency == "monthly":
        target_day = series.day_of_month if series.day_of_month is not None else prev_date.day
        zero_month = (prev_date.year * 12 + (prev_date.month - 1)) + series.interval
        next_year, next_month_zero = divmod(zero_month, 12)
        next_month = next_month_zero + 1
        last_day = calendar.monthrange(next_year, next_month)[1]
        next_date = date(next_year, next_month, min(target_day, last_day))
    else:
        raise ValidationFailedError("frequency", f"Unsupported series frequency '{series.frequency}'.")

    next_start_local = datetime.combine(next_date, prev_start_local.time(), tzinfo=zone)
    next_start_utc = next_start_local.astimezone(timezone.utc)
    return next_start_utc, next_start_utc + duration


def _series_visibility_filter(actor: Actor):
    return or_(
        MeetingSeries.created_by == actor.user_id,
        MeetingSeries.default_chair_user_id == actor.user_id,
        MeetingSeries.default_minute_taker_user_id == actor.user_id,
        exists(
            select(1)
            .select_from(Meeting)
            .join(MeetingAttendee, MeetingAttendee.meeting_id == Meeting.id)
            .where(
                Meeting.series_id == MeetingSeries.id,
                or_(
                    Meeting.organizer_user_id == actor.user_id,
                    Meeting.chair_user_id == actor.user_id,
                    Meeting.minute_taker_user_id == actor.user_id,
                    MeetingAttendee.user_id == actor.user_id,
                ),
            )
        ),
    )


async def _load_visible_series(session: AsyncSession, actor: Actor, series_id: uuid.UUID) -> MeetingSeries:
    series = await get_in_org(
        session,
        MeetingSeries,
        series_id,
        actor.organization_id,
        MeetingSeriesNotFoundError(str(series_id)),
    )
    if actor.has(permissions.MEETING_MANAGE):
        return series
    visible = (
        await session.execute(
            select(MeetingSeries.id).where(MeetingSeries.id == series.id, _series_visibility_filter(actor))
        )
    ).scalar_one_or_none()
    if visible is None:
        raise MeetingSeriesNotFoundError(str(series_id))
    return series


async def _latest_series_meeting(session: AsyncSession, series_id: uuid.UUID) -> Optional[Meeting]:
    latest = (
        await session.execute(
            select(Meeting)
            .where(Meeting.series_id == series_id, Meeting.status != "cancelled")
            .order_by(Meeting.starts_at.desc(), Meeting.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is not None:
        return latest
    return (
        await session.execute(
            select(Meeting)
            .where(Meeting.series_id == series_id)
            .order_by(Meeting.starts_at.desc(), Meeting.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _build_series_responses(
    session: AsyncSession, rows: list[MeetingSeries], directory: Directory
) -> list[MeetingSeriesResponse]:
    if not rows:
        return []
    series_ids = [s.id for s in rows]
    counts: dict[uuid.UUID, int] = {
        sid: count
        for sid, count in (
            await session.execute(
                select(Meeting.series_id, func.count(Meeting.id))
                .where(Meeting.series_id.in_(series_ids))
                .group_by(Meeting.series_id)
            )
        ).all()
    }
    users = await directory.users(
        [
            uid
            for s in rows
            for uid in (s.default_chair_user_id, s.default_minute_taker_user_id, s.created_by)
        ]
    )
    zone = await directory.timezone()
    items: list[MeetingSeriesResponse] = []
    for series in rows:
        next_starts_at: Optional[datetime] = None
        if series.is_active:
            latest = await _latest_series_meeting(session, series.id)
            if latest is not None:
                cand_start, _ = _next_occurrence_window(series, latest, zone)
                if series.ends_on is None or to_local(cand_start, zone).date() <= series.ends_on:
                    next_starts_at = cand_start
        items.append(
            MeetingSeriesResponse(
                id=series.id,
                title=series.title,
                kind=series.kind,
                frequency=series.frequency,
                interval=series.interval,
                weekday=series.weekday,
                day_of_month=series.day_of_month,
                ends_on=series.ends_on,
                default_chair_user_id=series.default_chair_user_id,
                default_chair=users[series.default_chair_user_id],
                default_minute_taker_user_id=series.default_minute_taker_user_id,
                default_minute_taker=(
                    users.get(series.default_minute_taker_user_id) if series.default_minute_taker_user_id else None
                ),
                default_attendees=[AttendeeInput.model_validate(a) for a in (series.default_attendees or [])],
                is_active=series.is_active,
                created_by=series.created_by,
                creator=users[series.created_by],
                meeting_count=counts.get(series.id, 0),
                next_starts_at=next_starts_at,
                created_at=_as_utc(series.created_at),
                updated_at=_as_utc(series.updated_at),
            )
        )
    return items


async def list_series(
    session: AsyncSession,
    actor: Actor,
    directory: Directory,
    *,
    is_active: Optional[bool] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MeetingSeriesResponse]:
    query = select(MeetingSeries).where(MeetingSeries.organization_id == actor.organization_id)
    if not actor.has(permissions.MEETING_MANAGE):
        query = query.where(_series_visibility_filter(actor))
    if is_active is not None:
        query = query.where(MeetingSeries.is_active == is_active)

    offset = 0
    if cursor:
        raw_offset = decode_cursor(cursor).get("offset")
        if isinstance(raw_offset, int) and raw_offset >= 0:
            offset = raw_offset

    rows = list(
        (
            await session.execute(
                query.order_by(MeetingSeries.created_at.desc(), MeetingSeries.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor({"offset": offset + limit}) if has_more and rows else None
    items = await _build_series_responses(session, rows, directory)
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def create_series(
    session: AsyncSession,
    actor: Actor,
    payload: MeetingSeriesCreate,
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingSeriesCreateResponse:
    org_id = actor.organization_id
    starts_at_utc = _as_utc(payload.starts_at)
    ends_at_utc = _as_utc(payload.ends_at)
    zone = await directory.timezone()
    starts_local = to_local(starts_at_utc, zone)
    await _validate_related_record(session, org_id, payload.related_type, payload.related_id)
    _canonical_attendees(payload.default_chair_user_id, payload.default_minute_taker_user_id, payload.default_attendees)

    weekday = (
        payload.weekday
        if payload.weekday is not None
        else (starts_local.weekday() if payload.frequency == "weekly" else None)
    )
    day_of_month = (
        payload.day_of_month
        if payload.day_of_month is not None
        else (starts_local.day if payload.frequency == "monthly" else None)
    )
    series = MeetingSeries(
        organization_id=org_id,
        title=payload.title,
        kind=payload.kind,
        frequency=payload.frequency,
        interval=payload.interval,
        weekday=weekday,
        day_of_month=day_of_month,
        ends_on=payload.ends_on,
        default_chair_user_id=payload.default_chair_user_id,
        default_minute_taker_user_id=payload.default_minute_taker_user_id,
        default_attendees=_series_attendees_json(payload.default_attendees),
        is_active=True,
        created_by=actor.user_id,
    )
    session.add(series)
    await session.flush()

    meeting_payload = MeetingCreate(
        title=payload.title,
        kind=payload.kind,
        starts_at=starts_at_utc,
        ends_at=ends_at_utc,
        location=payload.location,
        meeting_link=payload.meeting_link,
        chair_user_id=payload.default_chair_user_id,
        minute_taker_user_id=payload.default_minute_taker_user_id,
        client_id=payload.client_id,
        related_type=payload.related_type,
        related_id=payload.related_id,
        purpose=payload.purpose,
        attendees=payload.default_attendees,
        agenda=payload.agenda,
    )
    meeting = await _insert_meeting_with_code(
        session,
        org_id,
        series.id,
        meeting_payload,
        starts_at_utc,
        ends_at_utc,
        actor.user_id,
    )
    attendees = await _apply_attendees(session, org_id, meeting, payload.default_attendees)
    if payload.agenda:
        await _apply_agenda(session, org_id, meeting, payload.agenda)

    if communication_client is not None:
        event_type = "management.meeting.scheduled.v1"
        await communication_client.send_notification(
            organization_id=org_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees, exclude=actor.user_id)},
            data={"meeting_title": meeting.title, "starts_at": _format_local_when(starts_at_utc, zone), "location": meeting.location or "", "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Meeting scheduled: {meeting.title}",
            body=f"{meeting.code} on {_format_local_when(starts_at_utc, zone)}",
            action_url=f"/meetings/{meeting.id}",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, "scheduled"),
        )

    first_detail = await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)
    series_resp = (await _build_series_responses(session, [series], directory))[0]
    return MeetingSeriesCreateResponse(**series_resp.model_dump(), first_meeting=first_detail)


async def update_series(
    session: AsyncSession,
    actor: Actor,
    series_id: uuid.UUID,
    payload: MeetingSeriesUpdate,
    directory: Directory,
) -> MeetingSeriesResponse:
    series = await _load_visible_series(session, actor, series_id)
    if not actor.has(permissions.MEETING_MANAGE) and actor.user_id != series.created_by:
        raise PermissionDeniedError(
            permissions.MEETING_MANAGE,
            "Only the series creator or a meeting manager may update this series.",
        )

    changes = payload.model_dump(exclude_unset=True)
    next_freq = changes.get("frequency", series.frequency)
    next_weekday = changes["weekday"] if "weekday" in changes else series.weekday
    next_dom = changes["day_of_month"] if "day_of_month" in changes else series.day_of_month

    if next_freq == "weekly":
        if "day_of_month" in changes and changes["day_of_month"] is not None:
            raise ValidationFailedError("day_of_month", "day_of_month is only valid for monthly series.")
        if "frequency" in changes and "day_of_month" not in changes:
            changes["day_of_month"] = None
        next_dom = changes.get("day_of_month", None)
    elif next_freq == "monthly":
        if "weekday" in changes and changes["weekday"] is not None:
            raise ValidationFailedError("weekday", "weekday is only valid for weekly series.")
        if "frequency" in changes and "weekday" not in changes:
            changes["weekday"] = None
        next_weekday = changes.get("weekday", None)

    next_chair = changes.get("default_chair_user_id", series.default_chair_user_id)
    next_taker = changes.get("default_minute_taker_user_id", series.default_minute_taker_user_id)
    if "default_attendees" in changes:
        attendee_inputs = payload.default_attendees or []
        _canonical_attendees(next_chair, next_taker, attendee_inputs)
        changes["default_attendees"] = _series_attendees_json(attendee_inputs)
    elif "default_chair_user_id" in changes or "default_minute_taker_user_id" in changes:
        existing_inputs = [AttendeeInput.model_validate(a) for a in (series.default_attendees or [])]
        _canonical_attendees(next_chair, next_taker, existing_inputs)

    for field_name, value in changes.items():
        setattr(series, field_name, value)
    await session.flush()
    return (await _build_series_responses(session, [series], directory))[0]


async def create_next_series_meeting(
    session: AsyncSession,
    actor: Actor,
    series_id: uuid.UUID,
    payload: Optional[MeetingSeriesNextInput],
    directory: Directory,
    communication_client: Optional[CommunicationClient] = None,
) -> MeetingDetailResponse:
    series = await _load_visible_series(session, actor, series_id)
    if not series.is_active:
        raise InvalidStateTransitionError("meeting series", "inactive", "create next meeting for")

    latest = await _latest_series_meeting(session, series.id)
    if latest is None:
        raise InvalidStateTransitionError("meeting series", "empty", "create next meeting for")

    zone = await directory.timezone()
    calc_start, calc_end = _next_occurrence_window(series, latest, zone)
    next_start = _as_utc(payload.starts_at) if payload and payload.starts_at is not None else calc_start
    next_end = _as_utc(payload.ends_at) if payload and payload.ends_at is not None else (
        calc_end if (payload is None or payload.starts_at is None) else next_start + (_as_utc(latest.ends_at) - _as_utc(latest.starts_at))
    )
    if next_end <= next_start:
        raise ValidationFailedError("ends_at", "ends_at must be after starts_at.")
    next_local_date = to_local(next_start, zone).date()
    if series.ends_on is not None and next_local_date > series.ends_on:
        raise ValidationFailedError(
            "ends_on",
            f"Next occurrence {next_local_date.isoformat()} is past series end date {series.ends_on.isoformat()}.",
        )

    attendee_inputs = [AttendeeInput.model_validate(a) for a in (series.default_attendees or [])]
    standing_items = list(
        (
            await session.execute(
                select(MeetingAgendaItem)
                .where(MeetingAgendaItem.meeting_id == latest.id, MeetingAgendaItem.standing.is_(True))
                .order_by(MeetingAgendaItem.position.asc(), MeetingAgendaItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    agenda_inputs = [
        AgendaItemInput(
            title=item.title,
            presenter_user_id=item.presenter_user_id,
            duration_minutes=item.duration_minutes,
            standing=True,
        )
        for item in standing_items
    ]
    meeting_payload = MeetingCreate.model_validate(
        {
            "title": series.title,
            "kind": series.kind,
            "starts_at": next_start,
            "ends_at": next_end,
            "location": payload.location if payload and payload.location is not None else latest.location,
            "meeting_link": payload.meeting_link if payload and payload.meeting_link is not None else latest.meeting_link,
            "chair_user_id": series.default_chair_user_id,
            "minute_taker_user_id": series.default_minute_taker_user_id,
            "client_id": latest.client_id,
            "related_type": latest.related_type,
            "related_id": latest.related_id,
            "purpose": latest.purpose,
            "attendees": attendee_inputs,
            "agenda": agenda_inputs,
        }
    )
    await _validate_related_record(session, actor.organization_id, meeting_payload.related_type, meeting_payload.related_id)
    meeting = await _insert_meeting_with_code(
        session,
        actor.organization_id,
        series.id,
        meeting_payload,
        next_start,
        next_end,
        actor.user_id,
    )
    attendees = await _apply_attendees(session, actor.organization_id, meeting, attendee_inputs)
    if agenda_inputs:
        await _apply_agenda(session, actor.organization_id, meeting, agenda_inputs)

    if communication_client is not None:
        event_type = "management.meeting.scheduled.v1"
        await communication_client.send_notification(
            organization_id=actor.organization_id,
            recipient_user_ids=[],
            roles={"affected_user": _internal_user_ids(attendees, exclude=actor.user_id)},
            data={"meeting_title": meeting.title, "starts_at": _format_local_when(next_start, zone), "location": meeting.location or "", "actor_name": actor.name, "meeting_link": f"/meetings/{meeting.id}"},
            actor_user_id=actor.user_id,
            event_type=event_type,
            title=f"Meeting scheduled: {meeting.title}",
            body=f"{meeting.code} on {_format_local_when(next_start, zone)}",
            action_url=f"/meetings/{meeting.id}",
            subject_type="management.meeting",
            subject_id=meeting.id,
            source_event_id=_notification_event_id(event_type, meeting.id, "scheduled"),
        )

    return await build_meeting_detail(session, actor, meeting, directory, attendees=attendees)


async def list_matters_arising(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    directory: Directory,
    *,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MeetingActionItemSummaryResponse]:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    all_rows = await _load_matters_arising_rows(session, meeting)
    offset = 0
    if cursor:
        raw_offset = decode_cursor(cursor).get("offset")
        if isinstance(raw_offset, int) and raw_offset >= 0:
            offset = raw_offset
    slice_rows = all_rows[offset : offset + limit + 1]
    has_more = len(slice_rows) > limit
    page_rows = slice_rows[:limit]
    next_cursor = encode_cursor({"offset": offset + limit}) if has_more and page_rows else None
    items = await _action_item_summary_rows(session, page_rows, directory)
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def list_meeting_people(identity: IdentityClient, organization_id: uuid.UUID) -> list[MeetingPersonResponse]:
    """Active people in the organization (ids and names only) for meeting pickers."""
    try:
        names_map = await identity.people_names(organization_id)
    except ManagementServiceError as exc:
        logger.warning("People directory unavailable for meeting-people org=%s: %s", organization_id, exc.detail)
        raise PeopleDirectoryUnavailableError() from exc
    return [
        MeetingPersonResponse(id=uid, name=name)
        for uid, name in sorted(names_map.items(), key=lambda item: (item[1].lower(), str(item[0])))
    ]
