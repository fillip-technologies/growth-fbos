"""Tender & bid management (M1): lifecycle, bid/no-bid checklist, document pack, EMD tracking & win rate."""

from datetime import datetime, timezone
from typing import Any, Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientNotFoundError,
    DuplicateCodeError,
    InvalidStateTransitionError,
    OpportunityNotFoundError,
    PreconditionRequiredError,
    RevenueServiceError,
    TenderDocumentNotFoundError,
    TenderNotFoundError,
    VersionConflictError,
)
from models.client import Client
from models.opportunity import Opportunity
from models.tender import Tender, TenderChecklistItem, TenderDocument, TenderEvent
from schemas.common import PageMeta, PageResponse
from schemas.tender import (
    TenderChecklistItemResponse,
    TenderChecklistSet,
    TenderCreate,
    TenderDecision,
    TenderDocumentCreate,
    TenderDocumentResponse,
    TenderDocumentUpdate,
    TenderEmdUpdate,
    TenderEventResponse,
    TenderOutcome,
    TenderResponse,
    TenderSubmit,
    TenderSummaryResponse,
    TenderUpdate,
)

TERMINAL_STATUSES = {"no_bid", "won", "lost", "cancelled"}
DECIDABLE_STATUSES = {"draft", "evaluating", "preparing"}
SUBMITTABLE_STATUSES = {"preparing"}
OUTCOME_FROM_STATUSES = {"draft", "evaluating", "preparing", "submitted", "shortlisted"}
HELD_EMD_STATUSES = {"paid", "refund_due"}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _strip_naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


async def _next_tender_no(session: AsyncSession, org_id: uuid.UUID) -> str:
    year = _now().year
    prefix = f"TND-{year}-"
    existing = set(
        (
            await session.execute(
                select(Tender.tender_no).where(
                    Tender.organization_id == org_id,
                    Tender.tender_no.like(f"{prefix}%"),
                )
            )
        ).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


async def _get_tender(session: AsyncSession, org_id: uuid.UUID, tender_id: uuid.UUID) -> Tender:
    tender = (
        await session.execute(
            select(Tender).where(Tender.id == tender_id, Tender.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if tender is None:
        raise TenderNotFoundError(str(tender_id))
    return tender


async def _check_client_and_opportunity(
    session: AsyncSession,
    org_id: uuid.UUID,
    client_id: Optional[uuid.UUID],
    opportunity_id: Optional[uuid.UUID],
) -> None:
    if client_id is not None:
        exists = (
            await session.execute(
                select(Client.id).where(Client.id == client_id, Client.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if exists is None:
            raise ClientNotFoundError(str(client_id))
    if opportunity_id is not None:
        exists = (
            await session.execute(
                select(Opportunity.id).where(
                    Opportunity.id == opportunity_id, Opportunity.organization_id == org_id
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            raise OpportunityNotFoundError(str(opportunity_id))


def _record_event(
    session: AsyncSession,
    org_id: uuid.UUID,
    tender_id: uuid.UUID,
    event_type: str,
    actor_user_id: Optional[uuid.UUID],
    details: Optional[dict[str, Any]] = None,
) -> None:
    session.add(
        TenderEvent(
            organization_id=org_id,
            tender_id=tender_id,
            event_type=event_type,
            actor_user_id=actor_user_id,
            details=details,
        )
    )


async def _to_response(
    session: AsyncSession,
    tender: Tender,
    *,
    include_children: bool = True,
) -> TenderResponse:
    if include_children:
        await session.refresh(tender)
    checklist: list[TenderChecklistItemResponse] = []
    documents: list[TenderDocumentResponse] = []
    events: list[TenderEventResponse] = []
    if include_children:
        cl_rows = (
            await session.execute(
                select(TenderChecklistItem)
                .where(TenderChecklistItem.tender_id == tender.id)
                .order_by(TenderChecklistItem.seq.asc(), TenderChecklistItem.id.asc())
            )
        ).scalars().all()
        doc_rows = (
            await session.execute(
                select(TenderDocument)
                .where(TenderDocument.tender_id == tender.id)
                .order_by(TenderDocument.section.asc(), TenderDocument.created_at.asc())
            )
        ).scalars().all()
        ev_rows = (
            await session.execute(
                select(TenderEvent)
                .where(TenderEvent.tender_id == tender.id)
                .order_by(TenderEvent.created_at.desc(), TenderEvent.id.desc())
            )
        ).scalars().all()
        checklist = [TenderChecklistItemResponse.model_validate(item) for item in cl_rows]
        documents = [TenderDocumentResponse.model_validate(doc) for doc in doc_rows]
        events = [TenderEventResponse.model_validate(ev) for ev in ev_rows]

    return TenderResponse(
        id=tender.id,
        organization_id=tender.organization_id,
        tender_no=tender.tender_no,
        reference_no=tender.reference_no,
        title=tender.title,
        authority_name=tender.authority_name,
        client_id=tender.client_id,
        opportunity_id=tender.opportunity_id,
        owner_user_id=tender.owner_user_id,
        currency=tender.currency,
        estimated_value=float(tender.estimated_value),
        tender_fee=float(tender.tender_fee),
        emd_amount=float(tender.emd_amount),
        emd_mode=tender.emd_mode,
        emd_status=tender.emd_status,
        emd_reference=tender.emd_reference,
        emd_paid_at=tender.emd_paid_at,
        emd_refunded_at=tender.emd_refunded_at,
        publish_date=tender.publish_date,
        prebid_date=tender.prebid_date,
        submission_deadline=tender.submission_deadline,
        eligibility_notes=tender.eligibility_notes,
        bid_decision=tender.bid_decision,
        bid_decision_notes=tender.bid_decision_notes,
        bid_decided_by=tender.bid_decided_by,
        bid_decided_at=tender.bid_decided_at,
        technical_bid_summary=tender.technical_bid_summary,
        technical_submitted_at=tender.technical_submitted_at,
        financial_bid_amount=float(tender.financial_bid_amount) if tender.financial_bid_amount is not None else None,
        financial_submitted_at=tender.financial_submitted_at,
        awarded_value=float(tender.awarded_value) if tender.awarded_value is not None else None,
        award_date=tender.award_date,
        loss_reason=tender.loss_reason,
        status=tender.status,
        version=tender.version,
        created_by_user_id=tender.created_by_user_id,
        created_at=tender.created_at,
        updated_at=tender.updated_at,
        checklist=checklist,
        documents=documents,
        events=events,
    )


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


async def list_tenders(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    status: Optional[str] = None,
    bid_decision: Optional[str] = None,
    emd_status: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    owner_user_id: Optional[uuid.UUID] = None,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[TenderResponse]:
    query = select(Tender).where(Tender.organization_id == org_id)
    if status is not None:
        query = query.where(Tender.status == status)
    if bid_decision is not None:
        query = query.where(Tender.bid_decision == bid_decision)
    if emd_status is not None:
        query = query.where(Tender.emd_status == emd_status)
    if client_id is not None:
        query = query.where(Tender.client_id == client_id)
    if owner_user_id is not None:
        query = query.where(Tender.owner_user_id == owner_user_id)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(
            or_(
                Tender.title.ilike(pat),
                Tender.tender_no.ilike(pat),
                Tender.reference_no.ilike(pat),
                Tender.authority_name.ilike(pat),
            )
        )

    rows = list(
        (
            await session.execute(
                query.order_by(Tender.created_at.desc(), Tender.id.desc()).offset(offset).limit(limit + 1)
            )
        ).scalars().all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    return PageResponse(
        data=[await _to_response(session, t, include_children=False) for t in rows],
        page=PageMeta(has_more=has_more, limit=limit),
    )


async def summary(session: AsyncSession, org_id: uuid.UUID) -> TenderSummaryResponse:
    tenders = list((await session.execute(select(Tender).where(Tender.organization_id == org_id))).scalars().all())
    won = sum(1 for t in tenders if t.status == "won")
    lost = sum(1 for t in tenders if t.status == "lost")
    decided = won + lost
    return TenderSummaryResponse(
        total=len(tenders),
        draft_or_evaluating=sum(1 for t in tenders if t.status in {"draft", "evaluating"}),
        preparing=sum(1 for t in tenders if t.status == "preparing"),
        submitted_or_shortlisted=sum(1 for t in tenders if t.status in {"submitted", "shortlisted"}),
        won=won,
        lost=lost,
        no_bid=sum(1 for t in tenders if t.status == "no_bid"),
        cancelled=sum(1 for t in tenders if t.status == "cancelled"),
        win_rate_pct=round(won / decided * 100.0, 2) if decided > 0 else None,
        total_estimated_value=round(sum(float(t.estimated_value) for t in tenders), 2),
        total_awarded_value=round(sum(float(t.awarded_value or 0) for t in tenders if t.status == "won"), 2),
        emd_held_amount=round(sum(float(t.emd_amount) for t in tenders if t.emd_status in HELD_EMD_STATUSES), 2),
    )


async def create_tender(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    data: TenderCreate,
) -> TenderResponse:
    await _check_client_and_opportunity(session, org_id, data.client_id, data.opportunity_id)
    tender_no = data.tender_no.strip() if data.tender_no else await _next_tender_no(session, org_id)
    dup = (
        await session.execute(
            select(Tender.id).where(Tender.organization_id == org_id, Tender.tender_no == tender_no)
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise DuplicateCodeError(tender_no)

    emd_status = data.emd_status
    if emd_status is None:
        emd_status = "pending" if data.emd_amount > 0 else "not_required"

    tender = Tender(
        id=uuid.uuid4(),
        organization_id=org_id,
        tender_no=tender_no,
        reference_no=data.reference_no.strip(),
        title=data.title.strip(),
        authority_name=data.authority_name.strip(),
        client_id=data.client_id,
        opportunity_id=data.opportunity_id,
        owner_user_id=data.owner_user_id or actor_user_id,
        currency=data.currency.upper(),
        estimated_value=data.estimated_value,
        tender_fee=data.tender_fee,
        emd_amount=data.emd_amount,
        emd_mode=data.emd_mode,
        emd_status=emd_status,
        publish_date=data.publish_date,
        prebid_date=_strip_naive(data.prebid_date),
        submission_deadline=_strip_naive(data.submission_deadline),
        eligibility_notes=data.eligibility_notes,
        status="draft",
        version=1,
        created_by_user_id=actor_user_id,
    )
    session.add(tender)
    _record_event(
        session,
        org_id,
        tender.id,
        "created",
        actor_user_id,
        {"tender_no": tender_no, "reference_no": tender.reference_no},
    )
    await session.flush()
    return await _to_response(session, tender)


async def get_tender_response(session: AsyncSession, org_id: uuid.UUID, tender_id: uuid.UUID) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    return await _to_response(session, tender)


async def update_tender(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderUpdate,
    if_match: Optional[str],
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    _check_if_match(if_match, tender.version)
    if tender.status in TERMINAL_STATUSES:
        raise InvalidStateTransitionError(tender.status, "update")

    changes = data.model_dump(exclude_unset=True)
    await _check_client_and_opportunity(
        session,
        org_id,
        changes.get("client_id"),
        changes.get("opportunity_id"),
    )
    if "prebid_date" in changes:
        changes["prebid_date"] = _strip_naive(changes["prebid_date"])
    if "submission_deadline" in changes:
        changes["submission_deadline"] = _strip_naive(changes["submission_deadline"])
    if "currency" in changes and changes["currency"]:
        changes["currency"] = changes["currency"].upper()
    if "status" in changes and changes["status"] is not None:
        if tender.status not in {"draft", "evaluating"}:
            raise InvalidStateTransitionError(tender.status, f"set status to {changes['status']}")
    for k, v in changes.items():
        setattr(tender, k, v)
    tender.version += 1
    _record_event(session, org_id, tender.id, "updated", actor_user_id, {"fields": sorted(changes.keys())})
    await session.flush()
    return await _to_response(session, tender)


async def set_checklist(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderChecklistSet,
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    if tender.status in TERMINAL_STATUSES:
        raise InvalidStateTransitionError(tender.status, "edit checklist")

    existing = (
        await session.execute(select(TenderChecklistItem).where(TenderChecklistItem.tender_id == tender.id))
    ).scalars().all()
    for item in existing:
        await session.delete(item)
    await session.flush()

    for idx, entry in enumerate(data.items, start=1):
        session.add(
            TenderChecklistItem(
                tender_id=tender.id,
                seq=idx,
                category=entry.category,
                criterion=entry.criterion.strip(),
                met=entry.met,
                notes=entry.notes,
            )
        )
    if tender.status == "draft" and data.items:
        tender.status = "evaluating"
    tender.version += 1
    _record_event(session, org_id, tender.id, "checklist_updated", actor_user_id, {"count": len(data.items)})
    await session.flush()
    return await _to_response(session, tender)


async def add_document(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderDocumentCreate,
) -> TenderDocumentResponse:
    tender = await _get_tender(session, org_id, tender_id)
    doc = TenderDocument(
        id=uuid.uuid4(),
        tender_id=tender.id,
        title=data.title.strip(),
        section=data.section,
        document_id=data.document_id,
        required=data.required,
        submitted=data.submitted,
        notes=data.notes,
    )
    session.add(doc)
    _record_event(
        session,
        org_id,
        tender.id,
        "document_added",
        actor_user_id,
        {"title": doc.title, "section": doc.section, "document_id": str(doc.document_id) if doc.document_id else None},
    )
    await session.flush()
    return TenderDocumentResponse.model_validate(doc)


async def update_document(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    doc_item_id: uuid.UUID,
    data: TenderDocumentUpdate,
) -> TenderDocumentResponse:
    tender = await _get_tender(session, org_id, tender_id)
    doc = (
        await session.execute(
            select(TenderDocument).where(TenderDocument.id == doc_item_id, TenderDocument.tender_id == tender.id)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise TenderDocumentNotFoundError(str(doc_item_id))
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(doc, k, v)
    _record_event(session, org_id, tender.id, "document_updated", actor_user_id, {"doc_item_id": str(doc.id)})
    await session.flush()
    return TenderDocumentResponse.model_validate(doc)


async def remove_document(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    doc_item_id: uuid.UUID,
) -> None:
    tender = await _get_tender(session, org_id, tender_id)
    doc = (
        await session.execute(
            select(TenderDocument).where(TenderDocument.id == doc_item_id, TenderDocument.tender_id == tender.id)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise TenderDocumentNotFoundError(str(doc_item_id))
    _record_event(session, org_id, tender.id, "document_removed", actor_user_id, {"title": doc.title})
    await session.delete(doc)
    await session.flush()


async def record_decision(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderDecision,
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    if tender.status not in DECIDABLE_STATUSES:
        raise InvalidStateTransitionError(tender.status, f"bid decision ({data.decision})")

    now = _now()
    tender.bid_decision = data.decision
    tender.bid_decision_notes = data.notes
    tender.bid_decided_by = actor_user_id
    tender.bid_decided_at = now
    tender.status = "preparing" if data.decision == "go" else "no_bid"
    tender.version += 1
    _record_event(
        session,
        org_id,
        tender.id,
        f"decision_{data.decision}",
        actor_user_id,
        {"notes": data.notes},
    )
    await session.flush()
    return await _to_response(session, tender)


async def update_emd(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderEmdUpdate,
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    if data.emd_amount is not None:
        tender.emd_amount = data.emd_amount
    if data.emd_mode is not None:
        tender.emd_mode = data.emd_mode
    tender.emd_status = data.emd_status
    if data.emd_reference is not None:
        tender.emd_reference = data.emd_reference
    if data.emd_paid_at is not None:
        tender.emd_paid_at = data.emd_paid_at
    if data.emd_refunded_at is not None:
        tender.emd_refunded_at = data.emd_refunded_at
    tender.version += 1
    _record_event(
        session,
        org_id,
        tender.id,
        "emd_updated",
        actor_user_id,
        {"emd_status": tender.emd_status, "emd_amount": float(tender.emd_amount), "notes": data.notes},
    )
    await session.flush()
    return await _to_response(session, tender)


async def submit_bid(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderSubmit,
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    if tender.status not in SUBMITTABLE_STATUSES or tender.bid_decision != "go":
        raise InvalidStateTransitionError(tender.status, "submit bid (must hold a 'go' decision)")

    docs = (
        await session.execute(select(TenderDocument).where(TenderDocument.tender_id == tender.id))
    ).scalars().all()
    missing_docs = [d.title for d in docs if d.required and not d.submitted]
    if missing_docs:
        raise RevenueServiceError(
            422,
            "TENDER_REQUIRED_DOCUMENTS_MISSING",
            f"Mark all required document pack items as submitted before submitting ({', '.join(missing_docs)}).",
            meta={"missing_documents": missing_docs},
        )

    fin_amount = data.financial_bid_amount if data.financial_bid_amount is not None else tender.financial_bid_amount
    if fin_amount is None:
        raise RevenueServiceError(
            422,
            "FINANCIAL_BID_REQUIRED",
            "Provide financial_bid_amount before submitting the tender.",
        )

    now = _now()
    if data.technical_bid_summary is not None:
        tender.technical_bid_summary = data.technical_bid_summary
    tender.technical_submitted_at = tender.technical_submitted_at or now
    tender.financial_bid_amount = fin_amount
    tender.financial_submitted_at = now
    tender.status = "submitted"
    tender.version += 1
    _record_event(
        session,
        org_id,
        tender.id,
        "submitted",
        actor_user_id,
        {"financial_bid_amount": float(fin_amount)},
    )
    await session.flush()
    return await _to_response(session, tender)


async def record_outcome(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tender_id: uuid.UUID,
    data: TenderOutcome,
) -> TenderResponse:
    tender = await _get_tender(session, org_id, tender_id)
    if tender.status not in OUTCOME_FROM_STATUSES:
        raise InvalidStateTransitionError(tender.status, f"outcome {data.status}")
    if data.status in {"shortlisted", "won", "lost"} and tender.status not in {"submitted", "shortlisted"}:
        raise InvalidStateTransitionError(tender.status, f"record '{data.status}' before bid submission")
    if data.status == "won":
        awarded = data.awarded_value if data.awarded_value is not None else tender.financial_bid_amount
        if awarded is None:
            raise RevenueServiceError(422, "AWARDED_VALUE_REQUIRED", "Provide awarded_value for a won tender.")
        tender.awarded_value = awarded
        tender.award_date = data.award_date or _now().date()
        if tender.emd_status == "paid":
            tender.emd_status = "refund_due"
    elif data.status in {"lost", "cancelled"}:
        tender.loss_reason = data.loss_reason
        if tender.emd_status == "paid":
            tender.emd_status = "refund_due"

    tender.status = data.status
    tender.version += 1
    _record_event(
        session,
        org_id,
        tender.id,
        f"outcome_{data.status}",
        actor_user_id,
        {
            "awarded_value": float(tender.awarded_value) if tender.awarded_value is not None else None,
            "loss_reason": data.loss_reason,
        },
    )
    await session.flush()
    return await _to_response(session, tender)
