"""
What a contract billed, month by month (B5): the fees, the ad spend billed back, what is still a
draft and what was paid. The gateway's project profit screen reads it next to the costs.

An invoice belongs to the month of the service period it bills ("Services for January 2027"),
else to the month it was issued (a draft: the month it was made). Amounts are before tax, as
profit is; `invoiced`, `paid` and `balance_due` are what the customer owes and pays, with tax.
A credit or debit note counts in its original invoice's month.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ContractNotFoundError, RevenueServiceError
from finance.money import ZERO, as_float, to_decimal
from models.billing import BillingScheduleLine
from models.contract import Contract, ContractPaymentTerm
from models.invoice import Invoice
from schemas.contract_months import ContractMonth, ContractMonthsResponse
from services.campaign_service import MAX_SPEND_MONTHS, month_end, parse_month
from services.delivery_client import DeliveryClient

# Issued and still standing (a write-off is billed money that was not paid).
BILLED = ("issued", "partially_paid", "paid", "overdue", "written_off")
DRAFTS = ("draft", "pending_approval")
BILLED_DOCUMENTS = ("tax_invoice", "debit_note", "credit_note")


@dataclass
class _Month:
    fees_billed: Decimal = ZERO
    spend_rebilled: Decimal = ZERO
    drafted: Decimal = ZERO
    invoiced: Decimal = ZERO
    paid: Decimal = ZERO
    balance_due: Decimal = ZERO
    invoice_ids: list[uuid.UUID] = field(default_factory=list)


def month_range(from_month: str, to_month: str) -> tuple[date, date, list[str]]:
    start = parse_month(from_month)
    end = month_end(parse_month(to_month))
    count = (end.year - start.year) * 12 + end.month - start.month + 1
    if count < 1:
        raise RevenueServiceError(422, "MONTH_RANGE_INVALID", "'to' must be the same month as 'from' or later")
    if count > MAX_SPEND_MONTHS:
        raise RevenueServiceError(422, "MONTH_RANGE_INVALID", f"At most {MAX_SPEND_MONTHS} months can be asked for at once")
    index = start.year * 12 + start.month - 1
    months = [f"{i // 12}-{i % 12 + 1:02d}" for i in range(index, index + count)]
    return start, end, months


def _month_of(invoice: Invoice) -> Optional[str]:
    day = invoice.service_period_start or invoice.issue_date or (invoice.created_at.date() if invoice.created_at else None)
    return day.strftime("%Y-%m") if day else None


async def contract_months(
    session: AsyncSession,
    org_id: uuid.UUID,
    contract_id: uuid.UUID,
    from_month: str,
    to_month: str,
    delivery: Optional[DeliveryClient],
) -> ContractMonthsResponse:
    contract = await session.get(Contract, contract_id)
    if contract is None or contract.organization_id != org_id:
        raise ContractNotFoundError(str(contract_id))
    _, _, months = month_range(from_month, to_month)

    invoices = (await session.execute(
        select(Invoice).where(
            Invoice.organization_id == org_id,
            Invoice.contract_id == contract_id,
            Invoice.doc_type.in_(BILLED_DOCUMENTS),
        )
    )).scalars().all()
    # Notes may be raised without the contract on them: take every note of these invoices too.
    by_id = {invoice.id: invoice for invoice in invoices}
    notes = (await session.execute(
        select(Invoice).where(
            Invoice.organization_id == org_id,
            Invoice.original_invoice_id.in_(list(by_id)),
            Invoice.doc_type.in_(("credit_note", "debit_note")),
        )
    )).scalars().all() if by_id else []
    for note in notes:
        by_id.setdefault(note.id, note)

    spend_rebill_lines = await _spend_rebill_lines(session, [i.schedule_line_id for i in by_id.values() if i.schedule_line_id])

    totals: dict[str, _Month] = {month: _Month() for month in months}
    for invoice in by_id.values():
        original = by_id.get(invoice.original_invoice_id) if invoice.original_invoice_id else None
        anchor = original or invoice
        month = _month_of(anchor)
        if month not in totals:
            continue
        row = totals[month]
        taxable = to_decimal(invoice.taxable_total)
        if invoice.status in DRAFTS:
            if invoice.doc_type == "tax_invoice":
                row.drafted += taxable
                row.invoice_ids.append(invoice.id)
            continue
        if invoice.status not in BILLED:
            continue
        sign = -1 if invoice.doc_type == "credit_note" else 1
        if anchor.schedule_line_id in spend_rebill_lines:
            row.spend_rebilled += sign * taxable
        else:
            row.fees_billed += sign * taxable
        if invoice.doc_type != "credit_note":
            row.invoiced += to_decimal(invoice.grand_total)
            row.paid += to_decimal(invoice.amount_settled)
            row.balance_due += to_decimal(invoice.balance_due)
        row.invoice_ids.append(invoice.id)

    project_ids: Optional[list[uuid.UUID]] = None
    if delivery is not None:
        try:
            project_ids = await delivery.contract_project_ids(org_id, contract_id)
        except RevenueServiceError:
            project_ids = None  # unknown, never "none"

    return ContractMonthsResponse(
        contract_id=contract.id,
        client_id=contract.client_id,
        currency=contract.currency,
        project_ids=project_ids,
        months=[
            ContractMonth(
                month=month,
                fees_billed=as_float(row.fees_billed),
                spend_rebilled=as_float(row.spend_rebilled),
                drafted=as_float(row.drafted),
                invoiced=as_float(row.invoiced),
                paid=as_float(row.paid),
                balance_due=as_float(row.balance_due),
                invoice_ids=row.invoice_ids,
            )
            for month, row in totals.items()
        ],
    )


async def _spend_rebill_lines(session: AsyncSession, line_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """The schedule lines that bill back ad spend we paid (fee type spend_rebill)."""
    if not line_ids:
        return set()
    rows = await session.execute(
        select(BillingScheduleLine.id)
        .join(ContractPaymentTerm, ContractPaymentTerm.id == BillingScheduleLine.payment_term_id)
        .where(BillingScheduleLine.id.in_(line_ids), ContractPaymentTerm.fee_type == "spend_rebill")
    )
    return set(rows.scalars().all())
