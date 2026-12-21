"""Statutory payments service: TDS, PF, ESI, PT (Money plan step 4.9)."""
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import StatutoryPaymentNotFoundError
from finance.money import to_decimal
from models.statutory import StatutoryPayment
from schemas.common import PageResponse
from schemas.finance import LedgerEntryRef
from schemas.statutory import StatutoryPaymentCreate, StatutoryPaymentResponse
from services import bank_transactions, chart_of_accounts, payables_postings, periods
from services.pagination import paginate


async def _build_responses(
    session: AsyncSession, org_id: uuid.UUID, rows: list[StatutoryPayment]
) -> list[StatutoryPaymentResponse]:
    if not rows:
        return []
    entries = await payables_postings.standing_entries(
        session, org_id, payables_postings.STATUTORY_PAYMENT, [r.id for r in rows]
    )
    out = []
    for r in rows:
        data = StatutoryPaymentResponse.model_validate(r)
        out.append(data.model_copy(update={
            "ledger_entries": [LedgerEntryRef.model_validate(e) for e in entries.get(r.id, [])],
        }))
    return out


async def list_statutory_payments(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    kind: Optional[str] = None,
    period_month: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[StatutoryPaymentResponse]:
    query = select(StatutoryPayment).where(StatutoryPayment.organization_id == org_id)
    if kind:
        query = query.where(StatutoryPayment.kind == kind)
    if period_month:
        query = query.where(StatutoryPayment.period_month == period_month)
    rows, meta = await paginate(
        session, query, StatutoryPayment, limit, cursor,
        order_by=StatutoryPayment.payment_date, descending=True, page=page,
    )
    return PageResponse(data=await _build_responses(session, org_id, rows), page=meta)


async def get_statutory_payment(
    session: AsyncSession, org_id: uuid.UUID, payment_id: uuid.UUID
) -> StatutoryPaymentResponse:
    row = await session.get(StatutoryPayment, payment_id)
    if row is None or row.organization_id != org_id:
        raise StatutoryPaymentNotFoundError(str(payment_id))
    return (await _build_responses(session, org_id, [row]))[0]


async def create_statutory_payment(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payload: StatutoryPaymentCreate
) -> StatutoryPaymentResponse:
    await periods.open_period_on(session, org_id, payload.payment_date)
    if payload.paid_from_account_id is not None:
        await chart_of_accounts.money_account(session, org_id, payload.paid_from_account_id, "paid_from_account_id")

    amt = to_decimal(payload.amount)
    interest = to_decimal(payload.interest)
    late_fee = to_decimal(payload.late_fee)
    row = StatutoryPayment(
        id=uuid.uuid4(),
        organization_id=org_id,
        kind=payload.kind,
        tds_section=payload.tds_section.strip().upper() if payload.kind == "tds" and payload.tds_section else None,
        period_month=payload.period_month,
        challan_no=payload.challan_no,
        bsr_code=payload.bsr_code,
        payment_date=payload.payment_date,
        paid_from_account_id=payload.paid_from_account_id,
        amount=amt,
        interest=interest,
        late_fee=late_fee,
        total_paid=amt + interest + late_fee,
        notes=payload.notes,
        created_by=user_id,
    )
    session.add(row)
    await session.flush()
    await payables_postings.sync_statutory_payment(session, row, created_by=user_id)
    await session.commit()
    return await get_statutory_payment(session, org_id, row.id)


async def delete_statutory_payment(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payment_id: uuid.UUID
) -> None:
    row = await session.get(StatutoryPayment, payment_id)
    if row is None or row.organization_id != org_id:
        raise StatutoryPaymentNotFoundError(str(payment_id))
    await bank_transactions.ensure_record_not_reconciled(session, org_id, "statutory_payment", row.id)
    await periods.open_period_on(session, org_id, row.payment_date)
    await payables_postings.sync_statutory_payment(session, row, remove=True, created_by=user_id)
    await session.delete(row)
    await session.commit()
