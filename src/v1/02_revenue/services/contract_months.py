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
from schemas.contract_months import ContractMonth, ContractMonthsResponse, ContractTotals
from services.campaign_service import MAX_SPEND_MONTHS, month_end, parse_month
from services import finance_client
from services.delivery_client import DeliveryClient
from services.finance_client import InvoiceFacts

# Issued and still standing (a write-off is billed money that was not paid).
BILLED = ("issued", "partially_paid", "paid", "overdue", "written_off")
DRAFTS = ("draft", "pending_approval")
BILLED_DOCUMENTS = ("tax_invoice", "debit_note", "credit_note")
MAX_TOTALS_CONTRACTS = 200


@dataclass
class _Month:
    fees_billed: Decimal = ZERO
    spend_rebilled: Decimal = ZERO
    drafted: Decimal = ZERO
    invoiced: Decimal = ZERO
    paid: Decimal = ZERO
    balance_due: Decimal = ZERO
    # Tax on what was billed (issued invoices and debit notes, less credit notes); the whole-life view reads it.
    gst: Decimal = ZERO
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


def _month_of(invoice: InvoiceFacts) -> Optional[str]:
    day = invoice.service_period_start or invoice.issue_date or invoice.created_on
    return day.strftime("%Y-%m") if day else None


def _add_invoice(row: _Month, invoice: InvoiceFacts, anchor: InvoiceFacts, spend_rebill_lines: set[uuid.UUID]) -> None:
    """One invoice or note into its month: the one rule both the month view and the whole-life totals follow."""
    taxable = to_decimal(invoice.taxable_total)
    if invoice.status in DRAFTS:
        if invoice.doc_type == "tax_invoice":
            row.drafted += taxable
            row.invoice_ids.append(invoice.id)
        return
    if invoice.status not in BILLED:
        return
    sign = -1 if invoice.doc_type == "credit_note" else 1
    if anchor.schedule_line_id in spend_rebill_lines:
        row.spend_rebilled += sign * taxable
    else:
        row.fees_billed += sign * taxable
    row.gst += sign * (to_decimal(invoice.grand_total) - taxable)
    if invoice.doc_type != "credit_note":
        row.invoiced += to_decimal(invoice.grand_total)
        row.paid += to_decimal(invoice.amount_settled)
        row.balance_due += to_decimal(invoice.balance_due)
    row.invoice_ids.append(invoice.id)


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

    # Money answers the contract's invoices and every note of them (notes may lack the contract).
    by_id = {
        invoice.id: invoice
        for invoice in await finance_client.current().contract_invoices(org_id, [contract_id])
        if invoice.doc_type in BILLED_DOCUMENTS
    }

    spend_rebill_lines = await _spend_rebill_lines(session, [i.schedule_line_id for i in by_id.values() if i.schedule_line_id])

    totals: dict[str, _Month] = {month: _Month() for month in months}
    for invoice in by_id.values():
        original = by_id.get(invoice.original_invoice_id) if invoice.original_invoice_id else None
        anchor = original or invoice
        month = _month_of(anchor)
        if month not in totals:
            continue
        row = totals[month]
        _add_invoice(row, invoice, anchor, spend_rebill_lines)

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


async def contract_totals(
    session: AsyncSession, org_id: uuid.UUID, contract_ids: list[uuid.UUID]
) -> list[ContractTotals]:
    """Whole-life billing of each contract (the same rules as the months, with no month window): one read of
    Money's invoices and one of the schedule lines, whatever the number of contracts. A contract of another
    company or one that does not exist is left out."""
    wanted = list(dict.fromkeys(contract_ids))
    if len(wanted) > MAX_TOTALS_CONTRACTS:
        raise RevenueServiceError(422, "TOO_MANY_CONTRACTS", f"Ask for at most {MAX_TOTALS_CONTRACTS} contracts at a time")
    contracts = {
        c.id: c
        for c in (
            await session.execute(select(Contract).where(Contract.organization_id == org_id, Contract.id.in_(wanted)))
        ).scalars()
    } if wanted else {}
    if not contracts:
        return []
    by_id = {
        invoice.id: invoice
        for invoice in await finance_client.current().contract_invoices(org_id, list(contracts))
        if invoice.doc_type in BILLED_DOCUMENTS
    }
    spend_rebill_lines = await _spend_rebill_lines(session, [i.schedule_line_id for i in by_id.values() if i.schedule_line_id])
    totals: dict[uuid.UUID, _Month] = {cid: _Month() for cid in contracts}
    for invoice in by_id.values():
        original = by_id.get(invoice.original_invoice_id) if invoice.original_invoice_id else None
        anchor = original or invoice
        if anchor.contract_id in totals:  # a note may lack the contract: its original's decides
            _add_invoice(totals[anchor.contract_id], invoice, anchor, spend_rebill_lines)
    return [
        ContractTotals(
            contract_id=cid, currency=contracts[cid].currency, fees_billed=as_float(row.fees_billed),
            spend_rebilled=as_float(row.spend_rebilled), gst=as_float(row.gst), drafted=as_float(row.drafted),
            invoiced=as_float(row.invoiced), paid=as_float(row.paid), balance_due=as_float(row.balance_due),
        )
        for cid, row in totals.items()
    ]
