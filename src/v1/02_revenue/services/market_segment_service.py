"""Market segments CRUD and segment-level CRM pipeline summary."""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Iterable, Optional
import uuid

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidDateRangeError,
    InvalidMarketSegmentError,
    MarketSegmentCodeTakenError,
    MarketSegmentNotFoundError,
)
from models.client import Client
from models.invoice_series import ORGANIZATION_SCOPE, InvoiceSeries
from models.lead import Lead
from models.market_segment import MarketSegment
from models.opportunity import Opportunity
from schemas.common import Money
from schemas.market_segment import (
    MarketSegmentCreate,
    MarketSegmentResponse,
    MarketSegmentSummaryResponse,
    MarketSegmentSummaryRow,
    MarketSegmentUpdate,
)
from services.summary_service import OPEN_LEAD_STATUSES, _main_currency, _money

CLOSED_OPPORTUNITY_STAGES = ("won", "lost")


async def validate_active_segment(
    session: AsyncSession, org_id: uuid.UUID, segment_id: Optional[uuid.UUID]
) -> Optional[MarketSegment]:
    if segment_id is None:
        return None
    segment = await session.get(MarketSegment, segment_id)
    if segment is None or segment.organization_id != org_id:
        raise InvalidMarketSegmentError("Market segment not found in this organization.")
    if segment.archived:
        raise InvalidMarketSegmentError("Archived market segments cannot be assigned.")
    return segment


async def segment_names_by_id(
    session: AsyncSession, org_id: uuid.UUID, segment_ids: Iterable[Optional[uuid.UUID]]
) -> dict[uuid.UUID, str]:
    ids = {sid for sid in segment_ids if sid is not None}
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(MarketSegment.id, MarketSegment.name).where(
                MarketSegment.organization_id == org_id, MarketSegment.id.in_(ids)
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}


async def list_segments(
    session: AsyncSession, org_id: uuid.UUID, *, include_archived: bool = False
) -> list[MarketSegmentResponse]:
    query = select(MarketSegment).where(MarketSegment.organization_id == org_id)
    if not include_archived:
        query = query.where(MarketSegment.archived.is_(False))
    rows = (await session.execute(query.order_by(func.lower(MarketSegment.name), MarketSegment.id))).scalars().all()
    return [MarketSegmentResponse.model_validate(row) for row in rows]


# Segment codes run in one series per organization (doc_type `market_segment`, period `all`),
# taken under a row lock like lead numbers, so two segments added at once never share a code.
SEGMENT_SERIES = "market_segment"
SEGMENT_SERIES_PERIOD = "all"
SEGMENT_PREFIX = "SEG"


async def _code_taken(session: AsyncSession, org_id: uuid.UUID, code: str) -> bool:
    query = select(MarketSegment.id).where(MarketSegment.organization_id == org_id, MarketSegment.code == code)
    return (await session.execute(query.limit(1))).first() is not None


async def _next_segment_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    """The next free segment code (SEG-0001), skipping any code someone already typed by hand."""
    series = (
        await session.execute(
            select(InvoiceSeries)
            .where(
                InvoiceSeries.organization_id == org_id,
                InvoiceSeries.scope_key == ORGANIZATION_SCOPE,
                InvoiceSeries.doc_type == SEGMENT_SERIES,
                InvoiceSeries.fiscal_year == SEGMENT_SERIES_PERIOD,
            )
            .with_for_update()
        )
    ).scalars().first()
    if series is None:
        series = InvoiceSeries(
            organization_id=org_id, scope_key=ORGANIZATION_SCOPE, doc_type=SEGMENT_SERIES, prefix=SEGMENT_PREFIX,
            fiscal_year=SEGMENT_SERIES_PERIOD, next_number=1,
        )
        session.add(series)
        await session.flush()
    while True:
        code = f"{SEGMENT_PREFIX}-{series.next_number:04d}"
        series.next_number += 1
        if not await _code_taken(session, org_id, code):
            await session.flush()
            return code


async def create_segment(
    session: AsyncSession, org_id: uuid.UUID, payload: MarketSegmentCreate
) -> MarketSegmentResponse:
    code = payload.code or await _next_segment_code(session, org_id)
    if payload.code and await _code_taken(session, org_id, code):
        raise MarketSegmentCodeTakenError(code)

    segment = MarketSegment(
        organization_id=org_id,
        code=code,
        name=payload.name,
        description=payload.description,
        archived=False,
    )
    session.add(segment)
    await session.flush()
    return MarketSegmentResponse.model_validate(segment)


async def update_segment(
    session: AsyncSession, org_id: uuid.UUID, segment_id: uuid.UUID, payload: MarketSegmentUpdate
) -> MarketSegmentResponse:
    segment = (
        await session.execute(
            select(MarketSegment).where(MarketSegment.id == segment_id, MarketSegment.organization_id == org_id)
        )
    ).scalars().first()
    if segment is None:
        raise MarketSegmentNotFoundError(str(segment_id))

    changes = payload.model_dump(exclude_unset=True)
    if "code" in changes and changes["code"] != segment.code:
        dup = (
            await session.execute(
                select(MarketSegment.id).where(
                    MarketSegment.organization_id == org_id,
                    MarketSegment.code == changes["code"],
                    MarketSegment.id != segment.id,
                )
            )
        ).first()
        if dup:
            raise MarketSegmentCodeTakenError(changes["code"])

    for field_name, value in changes.items():
        setattr(segment, field_name, value)
    await session.flush()
    return MarketSegmentResponse.model_validate(segment)


async def segment_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> MarketSegmentSummaryResponse:
    if from_date is not None and to_date is not None and to_date < from_date:
        raise InvalidDateRangeError("'to' must be on or after 'from'")

    currency, mixed = await _main_currency(session, Opportunity, org_id)
    segments = list(
        (
            await session.execute(
                select(MarketSegment)
                .where(MarketSegment.organization_id == org_id)
                .order_by(func.lower(MarketSegment.name), MarketSegment.id)
            )
        )
        .scalars()
        .all()
    )

    client_rows = (
        await session.execute(
            select(
                Client.market_segment_id,
                func.count(),
                func.coalesce(func.sum(case((Client.is_key_account.is_(True), 1), else_=0)), 0),
            )
            .where(Client.organization_id == org_id)
            .group_by(Client.market_segment_id)
        )
    ).all()
    clients_by_seg = {seg_id: (int(total), int(key_cnt)) for seg_id, total, key_cnt in client_rows}

    lead_rows = (
        await session.execute(
            select(Lead.market_segment_id, func.count())
            .where(Lead.organization_id == org_id, Lead.status.in_(OPEN_LEAD_STATUSES))
            .group_by(Lead.market_segment_id)
        )
    ).all()
    leads_by_seg = {seg_id: int(cnt) for seg_id, cnt in lead_rows}

    pipe_rows = (
        await session.execute(
            select(Client.market_segment_id, func.coalesce(func.sum(Opportunity.expected_value), 0))
            .join(Client, Client.id == Opportunity.client_id)
            .where(Opportunity.organization_id == org_id, Opportunity.status.not_in(CLOSED_OPPORTUNITY_STAGES))
            .group_by(Client.market_segment_id)
        )
    ).all()
    pipeline_by_seg = {seg_id: Decimal(str(val or 0)) for seg_id, val in pipe_rows}

    closed_query = (
        select(Client.market_segment_id, Opportunity.status, func.count())
        .join(Client, Client.id == Opportunity.client_id)
        .where(Opportunity.organization_id == org_id, Opportunity.status.in_(CLOSED_OPPORTUNITY_STAGES))
    )
    if from_date is not None:
        start_dt = datetime.combine(from_date, time.min)
        closed_query = closed_query.where(
            or_(
                Opportunity.updated_at.is_not(None) & (Opportunity.updated_at >= start_dt),
                Opportunity.updated_at.is_(None)
                & Opportunity.expected_close_date.is_not(None)
                & (Opportunity.expected_close_date >= from_date),
            )
        )
    if to_date is not None:
        end_dt = datetime.combine(to_date, time.max)
        closed_query = closed_query.where(
            or_(
                Opportunity.updated_at.is_not(None) & (Opportunity.updated_at <= end_dt),
                Opportunity.updated_at.is_(None)
                & Opportunity.expected_close_date.is_not(None)
                & (Opportunity.expected_close_date <= to_date),
            )
        )
    closed_rows = (
        await session.execute(closed_query.group_by(Client.market_segment_id, Opportunity.status))
    ).all()
    won_by_seg: dict[Optional[uuid.UUID], int] = {}
    lost_by_seg: dict[Optional[uuid.UUID], int] = {}
    for seg_id, status, cnt in closed_rows:
        if status == "won":
            won_by_seg[seg_id] = int(cnt)
        elif status == "lost":
            lost_by_seg[seg_id] = int(cnt)

    def _build_row(
        seg_id: Optional[uuid.UUID], code: Optional[str], name: str, archived: bool
    ) -> MarketSegmentSummaryRow:
        customers, key_accounts = clients_by_seg.get(seg_id, (0, 0))
        open_leads = leads_by_seg.get(seg_id, 0)
        pipeline = pipeline_by_seg.get(seg_id, Decimal(0))
        won = won_by_seg.get(seg_id, 0)
        lost = lost_by_seg.get(seg_id, 0)
        return MarketSegmentSummaryRow(
            segment_id=seg_id,
            code=code,
            name=name,
            archived=archived,
            customers=customers,
            key_accounts=key_accounts,
            open_leads=open_leads,
            open_pipeline=_money(pipeline, currency),
            opportunities_won=won,
            opportunities_lost=lost,
        )

    rows: list[MarketSegmentSummaryRow] = []
    for seg in segments:
        row = _build_row(seg.id, seg.code, seg.name, seg.archived)
        has_activity = any(
            (row.customers, row.key_accounts, row.open_leads, row.open_pipeline.amount, row.opportunities_won, row.opportunities_lost)
        )
        if not seg.archived or has_activity:
            rows.append(row)

    rows.append(_build_row(None, None, "Unassigned", False))
    return MarketSegmentSummaryResponse(currency=currency, mixed_currencies=mixed, rows=rows)
