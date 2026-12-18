"""Support desk & SLA service (M6): tickets next to SLA alerts, Fixly visit linked by id only (G14)."""

from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcClientMismatchError,
    AmcNotFoundError,
    InvalidStateTransitionError,
    PreconditionRequiredError,
    SupportTicketNotFoundError,
    ValidationFailedError,
    VersionConflictError,
    WorkUnitNotFoundError,
)
from models.outbox import OutboxEvent
from models.knowledge import KbArticle, KbTicketLink
from models.support import SupportSlaPolicy, SupportTicket, SupportTicketComment
from models.work_unit import WorkUnit
from schemas.common import PageMeta, PageResponse
from schemas.support import (
    SupportSlaPolicyItem,
    SupportSlaPolicyResponse,
    SupportSlaPolicySet,
    SupportSummaryResponse,
    SupportTicketAmcRef,
    SupportTicketCreate,
    SupportTicketKbArticleRef,
    SupportTicketResponse,
    SupportTicketUpdate,
    TicketAssign,
    TicketCommentCreate,
    TicketCommentResponse,
    TicketEscalate,
    TicketResolve,
    TicketSurvey,
    TicketVerify,
)
from services.revenue_client import (
    AMC_UNAVAILABLE,
    AmcCoverageRef,
    RevenueClient,
    RevenueUnavailableError,
)

AMC_USAGE_RECORD = "delivery.amc_usage.record.v1"

DEFAULT_SLA_HOURS: dict[str, tuple[int, int]] = {
    "critical": (1, 4),
    "high": (4, 24),
    "medium": (8, 48),
    "low": (24, 72),
}
DONE_STATUSES = {"resolved", "verified", "closed"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def compute_sla_status(ticket: SupportTicket, now: Optional[datetime] = None) -> str:
    """Compute live SLA posture (`met`, `on_track`, `at_risk`, `breached`)."""
    now_dt = now or _now()
    created = _utc(ticket.created_at) if ticket.created_at else now_dt
    resp_due = _utc(ticket.sla_response_due_at)
    res_due = _utc(ticket.sla_resolution_due_at)

    if ticket.status in DONE_STATUSES:
        finished = _utc(ticket.resolved_at) if ticket.resolved_at else now_dt
        return "breached" if finished > res_due else "met"

    if ticket.first_responded_at is None and now_dt > resp_due:
        return "breached"
    if now_dt > res_due:
        return "breached"

    total_sec = max((res_due - created).total_seconds(), 1.0)
    elapsed_sec = max((now_dt - created).total_seconds(), 0.0)
    if (elapsed_sec / total_sec) >= 0.75:
        return "at_risk"
    if ticket.first_responded_at is None:
        resp_total = max((resp_due - created).total_seconds(), 1.0)
        resp_elapsed = max((now_dt - created).total_seconds(), 0.0)
        if (resp_elapsed / resp_total) >= 0.75:
            return "at_risk"
    return "on_track"


async def _next_ticket_no(session: AsyncSession, org_id: uuid.UUID) -> str:
    year = _now().year
    prefix = f"TKT-{year}-"
    existing = set(
        (
            await session.execute(
                select(SupportTicket.ticket_no).where(
                    SupportTicket.organization_id == org_id,
                    SupportTicket.ticket_no.like(f"{prefix}%"),
                )
            )
        ).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


async def _sla_hours_for(session: AsyncSession, org_id: uuid.UUID, priority: str) -> tuple[int, int, Optional[uuid.UUID]]:
    row = (
        await session.execute(
            select(SupportSlaPolicy).where(
                SupportSlaPolicy.organization_id == org_id,
                SupportSlaPolicy.priority == priority,
            )
        )
    ).scalar_one_or_none()
    if row is not None:
        return row.response_hours, row.resolution_hours, row.escalate_to_user_id
    resp_h, res_h = DEFAULT_SLA_HOURS[priority]
    return resp_h, res_h, None


async def _get_ticket(session: AsyncSession, org_id: uuid.UUID, ticket_id: uuid.UUID) -> SupportTicket:
    ticket = (
        await session.execute(
            select(SupportTicket).where(
                SupportTicket.id == ticket_id,
                SupportTicket.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise SupportTicketNotFoundError(str(ticket_id))
    return ticket


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None or not if_match.strip():
        raise PreconditionRequiredError()
    cleaned = if_match.strip().strip('"')
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip('"')
    try:
        expected = int(cleaned)
    except ValueError as exc:
        raise VersionConflictError(current_version) from exc
    if expected != current_version:
        raise VersionConflictError(current_version)


async def _to_response(
    session: AsyncSession,
    ticket: SupportTicket,
    *,
    include_comments: bool = True,
) -> SupportTicketResponse:
    comments: list[TicketCommentResponse] = []
    kb_articles: list[SupportTicketKbArticleRef] = []
    if include_comments:
        rows = (
            await session.execute(
                select(SupportTicketComment)
                .where(SupportTicketComment.ticket_id == ticket.id)
                .order_by(SupportTicketComment.created_at.asc(), SupportTicketComment.id.asc())
            )
        ).scalars().all()
        comments = [TicketCommentResponse.model_validate(c) for c in rows]
        kb_rows = (
            await session.execute(
                select(
                    KbArticle.id,
                    KbArticle.number,
                    KbArticle.title,
                    KbArticle.audience,
                    KbTicketLink.kind,
                )
                .join(KbTicketLink, KbTicketLink.article_id == KbArticle.id)
                .where(KbTicketLink.ticket_id == ticket.id)
                .order_by(KbTicketLink.created_at.asc())
            )
        ).all()
        kb_articles = [
            SupportTicketKbArticleRef(
                id=row.id,
                number=row.number,
                title=row.title,
                audience=row.audience,
                kind=row.kind,
            )
            for row in kb_rows
        ]
    return SupportTicketResponse(
        id=ticket.id,
        organization_id=ticket.organization_id,
        ticket_no=ticket.ticket_no,
        subject=ticket.subject,
        description=ticket.description,
        client_id=ticket.client_id,
        contact_email=ticket.contact_email,
        work_unit_id=ticket.work_unit_id,
        fixly_visit_id=ticket.fixly_visit_id,
        amc_id=ticket.amc_id,
        amc=(
            SupportTicketAmcRef(
                id=ticket.amc_id,
                amc_no=ticket.amc_no,
                covered=bool(ticket.amc_covered),
                over_limit=bool(ticket.amc_over_limit),
            )
            if ticket.amc_id is not None
            else None
        ),
        assigned_unit_id=ticket.assigned_unit_id,
        assignee_user_id=ticket.assignee_user_id,
        requester_user_id=ticket.requester_user_id,
        category=ticket.category,
        priority=ticket.priority,
        status=ticket.status,
        sla_status=compute_sla_status(ticket),
        sla_response_due_at=ticket.sla_response_due_at,
        sla_resolution_due_at=ticket.sla_resolution_due_at,
        first_responded_at=ticket.first_responded_at,
        resolved_at=ticket.resolved_at,
        verified_by_customer_at=ticket.verified_by_customer_at,
        verified_by_name=ticket.verified_by_name,
        closed_at=ticket.closed_at,
        escalation_level=ticket.escalation_level,
        escalated_at=ticket.escalated_at,
        csat_rating=ticket.csat_rating,
        csat_comment=ticket.csat_comment,
        version=ticket.version,
        created_by=ticket.created_by,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
        comments=comments,
        kb_articles=kb_articles,
    )


async def list_sla_policies(session: AsyncSession, org_id: uuid.UUID) -> list[SupportSlaPolicyResponse]:
    saved = {
        row.priority: row
        for row in (
            await session.execute(select(SupportSlaPolicy).where(SupportSlaPolicy.organization_id == org_id))
        ).scalars().all()
    }
    items: list[SupportSlaPolicyResponse] = []
    for prio in ("critical", "high", "medium", "low"):
        if prio in saved:
            row = saved[prio]
            items.append(
                SupportSlaPolicyResponse(
                    priority=prio,
                    response_hours=row.response_hours,
                    resolution_hours=row.resolution_hours,
                    escalate_to_user_id=row.escalate_to_user_id,
                )
            )
        else:
            resp_h, res_h = DEFAULT_SLA_HOURS[prio]
            items.append(SupportSlaPolicyResponse(priority=prio, response_hours=resp_h, resolution_hours=res_h))
    return items


async def replace_sla_policies(
    session: AsyncSession,
    org_id: uuid.UUID,
    data: SupportSlaPolicySet,
) -> list[SupportSlaPolicyResponse]:
    priorities = [item.priority for item in data.items]
    if len(set(priorities)) != len(priorities):
        raise ValidationFailedError("items", "Duplicate priority in SLA policy settings.")
    for item in data.items:
        if item.resolution_hours < item.response_hours:
            raise ValidationFailedError("items", f"{item.priority}: resolution_hours must be >= response_hours.")

    existing = {
        row.priority: row
        for row in (
            await session.execute(select(SupportSlaPolicy).where(SupportSlaPolicy.organization_id == org_id))
        ).scalars().all()
    }
    for item in data.items:
        row = existing.get(item.priority)
        if row is None:
            session.add(
                SupportSlaPolicy(
                    organization_id=org_id,
                    priority=item.priority,
                    response_hours=item.response_hours,
                    resolution_hours=item.resolution_hours,
                    escalate_to_user_id=item.escalate_to_user_id,
                )
            )
        else:
            row.response_hours = item.response_hours
            row.resolution_hours = item.resolution_hours
            row.escalate_to_user_id = item.escalate_to_user_id
    await session.flush()
    return await list_sla_policies(session, org_id)


async def list_tickets(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    amc_id: Optional[uuid.UUID] = None,
    assignee_user_id: Optional[uuid.UUID] = None,
    breached_only: bool = False,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[SupportTicketResponse]:
    query = select(SupportTicket).where(SupportTicket.organization_id == org_id)
    if status is not None:
        query = query.where(SupportTicket.status == status)
    if priority is not None:
        query = query.where(SupportTicket.priority == priority)
    if client_id is not None:
        query = query.where(SupportTicket.client_id == client_id)
    if amc_id is not None:
        query = query.where(SupportTicket.amc_id == amc_id)
    if assignee_user_id is not None:
        query = query.where(SupportTicket.assignee_user_id == assignee_user_id)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(SupportTicket.ticket_no.ilike(pat), SupportTicket.subject.ilike(pat)))

    rows = list((await session.execute(query.order_by(SupportTicket.created_at.desc(), SupportTicket.id.desc()))).scalars().all())
    now_dt = _now()
    if breached_only:
        rows = [t for t in rows if compute_sla_status(t, now_dt) == "breached"]

    sliced = rows[offset : offset + limit]
    return PageResponse(
        data=[await _to_response(session, t, include_comments=False) for t in sliced],
        page=PageMeta(has_more=len(rows) > offset + limit, limit=limit),
    )


async def summary(session: AsyncSession, org_id: uuid.UUID) -> SupportSummaryResponse:
    tickets = list(
        (await session.execute(select(SupportTicket).where(SupportTicket.organization_id == org_id))).scalars().all()
    )
    now_dt = _now()
    slas = [compute_sla_status(t, now_dt) for t in tickets]
    ratings = [t.csat_rating for t in tickets if t.csat_rating is not None]
    return SupportSummaryResponse(
        total=len(tickets),
        open_count=sum(1 for t in tickets if t.status not in DONE_STATUSES),
        resolved_or_closed=sum(1 for t in tickets if t.status in DONE_STATUSES),
        breached_count=sum(1 for s in slas if s == "breached"),
        at_risk_count=sum(1 for s in slas if s == "at_risk"),
        escalated_count=sum(1 for t in tickets if t.escalation_level > 0),
        linked_fixly_visits=sum(1 for t in tickets if t.fixly_visit_id is not None),
        avg_csat_rating=round(sum(ratings) / len(ratings), 2) if ratings else None,
    )


async def _check_ticket_amc(
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    client_id: Optional[uuid.UUID],
    priority: str,
    revenue: Optional[RevenueClient],
) -> AmcCoverageRef:
    if revenue is None:
        raise RevenueUnavailableError(AMC_UNAVAILABLE)
    cov = await revenue.amc_coverage(org_id, amc_id, priority=priority, counted_by="tickets")
    if cov is None:
        raise AmcNotFoundError(str(amc_id))
    if client_id is not None and cov.client_id is not None and cov.client_id != client_id:
        raise AmcClientMismatchError()
    return cov


async def _sla_for_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    priority: str,
    cov: Optional[AmcCoverageRef],
) -> tuple[int, int]:
    resp_h, res_h, _ = await _sla_hours_for(session, org_id, priority)
    if cov is not None and cov.covered and cov.service_level is not None:
        return cov.service_level.response_hours, cov.service_level.resolution_hours
    return resp_h, res_h


async def create_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    data: SupportTicketCreate,
    revenue: Optional[RevenueClient] = None,
) -> SupportTicketResponse:
    if data.work_unit_id is not None:
        unit = (
            await session.execute(
                select(WorkUnit.id).where(WorkUnit.id == data.work_unit_id, WorkUnit.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if unit is None:
            raise WorkUnitNotFoundError(str(data.work_unit_id))

    cov: Optional[AmcCoverageRef] = None
    if data.amc_id is not None:
        cov = await _check_ticket_amc(org_id, data.amc_id, data.client_id, data.priority, revenue)

    now = _now()
    resp_h, res_h = await _sla_for_ticket(session, org_id, data.priority, cov)
    ticket_no = await _next_ticket_no(session, org_id)
    ticket = SupportTicket(
        id=uuid.uuid4(),
        organization_id=org_id,
        ticket_no=ticket_no,
        subject=data.subject.strip(),
        description=data.description,
        client_id=data.client_id,
        contact_email=data.contact_email,
        work_unit_id=data.work_unit_id,
        fixly_visit_id=data.fixly_visit_id,
        amc_id=data.amc_id,
        amc_no=cov.amc_no if cov else None,
        amc_covered=cov.covered if cov else False,
        amc_over_limit=cov.over_limit if cov else False,
        amc_usage_kind=cov.kind if cov else None,
        assigned_unit_id=data.assigned_unit_id,
        assignee_user_id=data.assignee_user_id,
        requester_user_id=actor_user_id,
        category=data.category.strip(),
        priority=data.priority,
        status="open",
        sla_response_due_at=now + timedelta(hours=resp_h),
        sla_resolution_due_at=now + timedelta(hours=res_h),
        created_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(ticket)
    await session.flush()
    return await _to_response(session, ticket)


async def get_ticket_response(session: AsyncSession, org_id: uuid.UUID, ticket_id: uuid.UUID) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    return await _to_response(session, ticket)


async def update_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    data: SupportTicketUpdate,
    if_match: Optional[str],
    revenue: Optional[RevenueClient] = None,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    _check_if_match(if_match, ticket.version)
    if ticket.status == "closed":
        raise InvalidStateTransitionError(ticket.status, "update")

    changes = data.model_dump(exclude_unset=True)
    if "work_unit_id" in changes and changes["work_unit_id"] is not None:
        unit = (
            await session.execute(
                select(WorkUnit.id).where(WorkUnit.id == changes["work_unit_id"], WorkUnit.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if unit is None:
            raise WorkUnitNotFoundError(str(changes["work_unit_id"]))

    next_amc_id = changes["amc_id"] if "amc_id" in changes else ticket.amc_id
    next_client_id = changes["client_id"] if "client_id" in changes else ticket.client_id
    next_priority = changes.get("priority") or ticket.priority
    amc_changed = "amc_id" in changes and changes["amc_id"] != ticket.amc_id
    priority_changed = "priority" in changes and changes["priority"] and changes["priority"] != ticket.priority
    client_changed = "client_id" in changes and changes["client_id"] != ticket.client_id

    cov: Optional[AmcCoverageRef] = None
    if next_amc_id is not None and (amc_changed or priority_changed or client_changed or "amc_id" in changes):
        cov = await _check_ticket_amc(org_id, next_amc_id, next_client_id, next_priority, revenue)

    now = _now()
    if "amc_id" in changes and next_amc_id is None:
        ticket.amc_no = None
        ticket.amc_covered = False
        ticket.amc_over_limit = False
        ticket.amc_usage_kind = None
        resp_h, res_h, _ = await _sla_hours_for(session, org_id, next_priority)
        created = _utc(ticket.created_at)
        ticket.sla_response_due_at = created + timedelta(hours=resp_h)
        ticket.sla_resolution_due_at = created + timedelta(hours=res_h)
    elif cov is not None:
        ticket.amc_no = cov.amc_no
        ticket.amc_covered = cov.covered
        ticket.amc_over_limit = cov.over_limit
        ticket.amc_usage_kind = cov.kind
        resp_h, res_h = await _sla_for_ticket(session, org_id, next_priority, cov)
        created = _utc(ticket.created_at)
        ticket.sla_response_due_at = created + timedelta(hours=resp_h)
        ticket.sla_resolution_due_at = created + timedelta(hours=res_h)
    elif priority_changed:
        resp_h, res_h, _ = await _sla_hours_for(session, org_id, next_priority)
        created = _utc(ticket.created_at)
        ticket.sla_response_due_at = created + timedelta(hours=resp_h)
        ticket.sla_resolution_due_at = created + timedelta(hours=res_h)

    for k, v in changes.items():
        setattr(ticket, k, v)
    if changes.get("status") in {"acknowledged", "in_progress"} and ticket.first_responded_at is None:
        ticket.first_responded_at = now
    ticket.version += 1
    ticket.updated_at = now
    await session.flush()
    return await _to_response(session, ticket)


async def assign_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    data: TicketAssign,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status == "closed":
        raise InvalidStateTransitionError(ticket.status, "assign")
    now = _now()
    ticket.assignee_user_id = data.assignee_user_id
    if data.assigned_unit_id is not None:
        ticket.assigned_unit_id = data.assigned_unit_id
    if ticket.status == "open":
        ticket.status = "in_progress"
    if ticket.first_responded_at is None:
        ticket.first_responded_at = now
    ticket.version += 1
    ticket.updated_at = now
    await session.flush()
    return await _to_response(session, ticket)


async def add_comment(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    actor_name: str,
    ticket_id: uuid.UUID,
    data: TicketCommentCreate,
) -> TicketCommentResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    now = _now()
    comment = SupportTicketComment(
        id=uuid.uuid4(),
        ticket_id=ticket.id,
        author_user_id=actor_user_id,
        author_name=actor_name,
        is_internal=data.is_internal,
        body=data.body.strip(),
        created_at=now,
    )
    session.add(comment)
    if not data.is_internal and ticket.first_responded_at is None:
        ticket.first_responded_at = now
        if ticket.status == "open":
            ticket.status = "in_progress"
    ticket.updated_at = now
    await session.flush()
    return TicketCommentResponse.model_validate(comment)


async def escalate_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    actor_name: str,
    ticket_id: uuid.UUID,
    data: TicketEscalate,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status in DONE_STATUSES:
        raise InvalidStateTransitionError(ticket.status, "escalate")
    now = _now()
    _, _, default_escalate_to = await _sla_hours_for(session, org_id, ticket.priority)
    target_user = data.escalate_to_user_id or default_escalate_to
    if target_user is not None:
        ticket.assignee_user_id = target_user
    ticket.escalation_level += 1
    ticket.escalated_at = now
    ticket.version += 1
    ticket.updated_at = now
    if data.note:
        session.add(
            SupportTicketComment(
                id=uuid.uuid4(),
                ticket_id=ticket.id,
                author_user_id=actor_user_id,
                author_name=actor_name,
                is_internal=True,
                body=f"Escalated (L{ticket.escalation_level}): {data.note}",
                created_at=now,
            )
        )
    await session.flush()
    return await _to_response(session, ticket)


async def resolve_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    actor_name: str,
    ticket_id: uuid.UUID,
    data: TicketResolve,
    revenue: Optional[RevenueClient] = None,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status in {"closed", "resolved", "verified"}:
        raise InvalidStateTransitionError(ticket.status, "resolve")
    now = _now()
    ticket.status = "resolved"
    ticket.resolved_at = now
    if ticket.first_responded_at is None:
        ticket.first_responded_at = now
    ticket.version += 1
    ticket.updated_at = now
    if data.resolution_note:
        session.add(
            SupportTicketComment(
                id=uuid.uuid4(),
                ticket_id=ticket.id,
                author_user_id=actor_user_id,
                author_name=actor_name,
                is_internal=False,
                body=f"Resolved: {data.resolution_note}",
                created_at=now,
            )
        )
    if ticket.amc_id is not None and ticket.amc_covered and ticket.amc_usage_kind:
        used_on = now.date().isoformat()
        try:
            if revenue is None:
                raise RevenueUnavailableError(AMC_UNAVAILABLE)
            await revenue.record_amc_usage(
                org_id,
                ticket.amc_id,
                kind=ticket.amc_usage_kind,
                source_id=ticket.id,
                used_on=used_on,
                quantity=1.0,
                source="ticket",
            )
        except RevenueUnavailableError:
            session.add(
                OutboxEvent(
                    organization_id=org_id,
                    destination="revenue",
                    event_type=AMC_USAGE_RECORD,
                    payload={
                        "amc_id": str(ticket.amc_id),
                        "kind": ticket.amc_usage_kind,
                        "quantity": 1,
                        "source": "ticket",
                        "source_id": str(ticket.id),
                        "used_on": used_on,
                    },
                )
            )
    await session.flush()
    return await _to_response(session, ticket)


async def verify_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    data: TicketVerify,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status != "resolved":
        raise InvalidStateTransitionError(ticket.status, "verify (must be resolved first)")
    now = _now()
    ticket.status = "verified"
    ticket.verified_by_customer_at = now
    ticket.verified_by_name = data.verified_by_name
    if data.csat_rating is not None:
        ticket.csat_rating = data.csat_rating
        ticket.csat_comment = data.csat_comment
    ticket.version += 1
    ticket.updated_at = now
    await session.flush()
    return await _to_response(session, ticket)


async def record_survey(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    data: TicketSurvey,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status not in DONE_STATUSES:
        raise InvalidStateTransitionError(ticket.status, "record satisfaction survey before ticket resolution")
    ticket.csat_rating = data.csat_rating
    ticket.csat_comment = data.csat_comment
    ticket.updated_at = _now()
    await session.flush()
    return await _to_response(session, ticket)


async def close_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status not in {"resolved", "verified"}:
        raise InvalidStateTransitionError(ticket.status, "close (must be resolved or verified)")
    now = _now()
    ticket.status = "closed"
    ticket.closed_at = now
    ticket.version += 1
    ticket.updated_at = now
    await session.flush()
    return await _to_response(session, ticket)


async def reopen_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> SupportTicketResponse:
    ticket = await _get_ticket(session, org_id, ticket_id)
    if ticket.status not in DONE_STATUSES:
        raise InvalidStateTransitionError(ticket.status, "reopen")
    now = _now()
    ticket.status = "reopened"
    ticket.closed_at = None
    ticket.version += 1
    ticket.updated_at = now
    await session.flush()
    return await _to_response(session, ticket)
