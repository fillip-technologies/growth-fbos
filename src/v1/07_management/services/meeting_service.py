"""
Meetings & Minutes of Meeting: scheduling, attendance, agenda, proceedings, decisions, and action items.

Record-level rules live here on top of `management.meeting.*` permissions:
- `may_see`: `meeting.manage`, or `meeting.read` while organizer, chair, minute-taker, or attendee; else 404.
- `may_edit`: `meeting.manage`, or `meeting.write` while organizer or chair, and status in `scheduled`/`held`.
- `cancel`: `meeting.manage`, or `meeting.write` while organizer, and status == `scheduled`.
- Chair-only approval stays exclusively with `chair_user_id`, even against `meeting.manage`.
"""

from datetime import date, datetime, time, timezone
from typing import Optional
import uuid

from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    InvalidStateTransitionError,
    MeetingCancelledError,
    MeetingNotFoundError,
    MinutesLockedError,
    PermissionDeniedError,
    ValidationFailedError,
)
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
    AgendaItemInput,
    AttendeeInput,
    MeetingActionItemResponse,
    MeetingAgendaItemResponse,
    MeetingAttendeeResponse,
    MeetingCancel,
    MeetingCreate,
    MeetingDecisionResponse,
    MeetingDetailResponse,
    MeetingMinutesVersionResponse,
    MeetingSummaryResponse,
    MeetingUpdate,
)
from services.common import Directory, get_in_org
from services.identity_client import Actor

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

    for pos, entry in enumerate(items, start=1):
        if entry.id is not None:
            if entry.id in seen_ids:
                raise ValidationFailedError("items", f"Duplicate agenda item id '{entry.id}'.")
            current = by_id.get(entry.id)
            if current is None:
                raise ValidationFailedError("items", f"Agenda item '{entry.id}' does not belong to this meeting.")
            seen_ids.add(entry.id)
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

    removed_ids = [item.id for item in existing if item.id not in seen_ids]
    if removed_ids:
        linked_decisions = (
            await session.execute(
                select(MeetingDecision).where(MeetingDecision.agenda_item_id.in_(removed_ids))
            )
        ).scalars().all()
        for decision in linked_decisions:
            decision.agenda_item_id = None
        linked_actions = (
            await session.execute(
                select(MeetingActionItem).where(MeetingActionItem.agenda_item_id.in_(removed_ids))
            )
        ).scalars().all()
        for action in linked_actions:
            action.agenda_item_id = None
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


async def create_meeting(
    session: AsyncSession,
    actor: Actor,
    payload: MeetingCreate,
    directory: Directory,
) -> MeetingDetailResponse:
    org_id = actor.organization_id
    starts_at_utc = _as_utc(payload.starts_at)
    ends_at_utc = _as_utc(payload.ends_at)

    # Validate attendees early before creating series or meeting rows.
    _canonical_attendees(payload.chair_user_id, payload.minute_taker_user_id, payload.attendees)

    series_id: Optional[uuid.UUID] = None
    if payload.repeat is not None:
        repeat = payload.repeat
        weekday = (
            repeat.weekday
            if repeat.weekday is not None
            else (starts_at_utc.weekday() if repeat.frequency == "weekly" else None)
        )
        day_of_month = (
            repeat.day_of_month
            if repeat.day_of_month is not None
            else (starts_at_utc.day if repeat.frequency == "monthly" else None)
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

    meeting: Optional[Meeting] = None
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
            organizer_user_id=actor.user_id,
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
            meeting = candidate
            break
        except IntegrityError:
            if attempt == 1:
                raise
    assert meeting is not None

    attendees = await _apply_attendees(session, org_id, meeting, payload.attendees)
    if payload.agenda:
        await _apply_agenda(session, org_id, meeting, payload.agenda)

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
) -> MeetingDetailResponse:
    meeting, _ = await _load_visible_meeting(session, actor, meeting_id)
    _require_may_edit(actor, meeting)

    changes = payload.model_dump(exclude_unset=True)
    new_starts = _as_utc(changes["starts_at"]) if changes.get("starts_at") is not None else _as_utc(meeting.starts_at)
    new_ends = _as_utc(changes["ends_at"]) if changes.get("ends_at") is not None else _as_utc(meeting.ends_at)
    if new_ends <= new_starts:
        raise ValidationFailedError("ends_at", "ends_at must be after starts_at.")

    new_related_type = changes.get("related_type", meeting.related_type)
    new_related_id = changes.get("related_id", meeting.related_id)
    if (new_related_type is None) != (new_related_id is None):
        raise ValidationFailedError("related_type", "related_type and related_id must both be set or both cleared.")

    if "starts_at" in changes and changes["starts_at"] is not None:
        changes["starts_at"] = new_starts
    if "ends_at" in changes and changes["ends_at"] is not None:
        changes["ends_at"] = new_ends

    if "chair_user_id" in changes and changes["chair_user_id"] is None:
        raise ValidationFailedError("chair_user_id", "chair_user_id cannot be null.")

    leadership_changed = (
        "chair_user_id" in changes or "minute_taker_user_id" in changes
    )
    for field_name, value in changes.items():
        setattr(meeting, field_name, value)
    await session.flush()

    if leadership_changed:
        await _reconcile_leadership_attendees(session, actor.organization_id, meeting)

    return await build_meeting_detail(session, actor, meeting, directory)


async def cancel_meeting(
    session: AsyncSession,
    actor: Actor,
    meeting_id: uuid.UUID,
    payload: MeetingCancel,
    directory: Directory,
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
    return await build_meeting_detail(session, actor, meeting, directory)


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
