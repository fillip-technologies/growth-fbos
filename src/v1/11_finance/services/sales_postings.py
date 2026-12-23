"""
What billing posts to the ledger (Money plan phase 2, P2-f), in the same transaction as the document.

- A tax invoice or debit note, once issued (`issued`, on its issue date): Dr Trade receivables (the
  total) / Cr Income from services per line (before tax, the line's offering as a dimension),
  Cr each tax charged to its output account (CGST, SGST/UTGST, IGST, cess; anything else to
  "Other taxes collected"), and the rounding to "Rounding off".
- A credit note (`issued`): the same lines the other way round.
- A payment received (`received`, on its date): Dr the received-in account (what reached it), Dr bank
  and gateway charges, Dr TDS receivable (TDS given for the whole payment) / Cr Advances from
  customers: until it is allocated, the money is the customer's advance.
- Each allocation (`applied`, on its date): Dr Advances from customers (the cash), Dr TDS receivable,
  Dr GST TDS receivable / Cr Trade receivables. So an unallocated payment stays an advance.
- A write-off (`written_off`): Dr Bad debts written off / Cr Trade receivables.
- Proforma invoices and drafts post nothing (they are not tax documents and owe nothing).

Reverse-charge taxes are the customer's to pay, so they are not posted. Documents in a currency
other than the books' (INR) are not posted yet, as in phase 1. Every line carries the customer
(party) and, on tax lines, the GSTIN it was charged under. Nothing here commits.
"""
from collections import defaultdict
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, to_decimal
from models.document_tax import DocumentTaxLine
from models.invoice import Invoice, InvoiceLine
from models.payment import Payment, PaymentAllocation
from models.receivables import InvoiceWriteOff
from services import chart_of_accounts as chart, deferred_income
from services.ledger_postings import SERVICE, money_account_id, standing_entries
from services.posting import BOOKS_CURRENCY, Desired, LineSpec, Source, current_entries, sync_source

INVOICE, PAYMENT, ALLOCATION, WRITE_OFF = "invoice", "payment", "payment_allocation", "invoice_write_off"
POSTED_DOC_TYPES = ("tax_invoice", "debit_note", "credit_note")
UNPOSTED_STATUSES = ("draft", "pending_approval", "cancelled")
TAX_DOCUMENT = "invoice"  # DocumentTaxLine.document_type of every invoice
CHARGED_BEHAVIOURS = ("added", "collected")
OUTPUT_ACCOUNT_KEYS = {
    "cgst": "gst_output_cgst",
    "sgst": "gst_output_sgst",
    "igst": "gst_output_igst",
    "cess": "gst_output_cess",
}
OTHER_OUTPUT_KEY = "tax_output_other"


def _source(organization_id: uuid.UUID, source_type: str, source_id: uuid.UUID) -> Source:
    return Source(organization_id, SERVICE, source_type, source_id)


async def _key(session: AsyncSession, organization_id: uuid.UUID, key: str) -> uuid.UUID:
    return (await chart.system_account(session, organization_id, key)).id


def _party(client_id: uuid.UUID) -> dict:
    return {"party_type": "customer", "party_id": client_id}


def _side(amount: Decimal, debit: bool) -> dict:
    """`amount` on the debit or credit side; a negative amount goes to the other side."""
    if amount < ZERO:
        amount, debit = -amount, not debit
    return {"debit": amount} if debit else {"credit": amount}


async def _invoice_lines(
    session: AsyncSession, invoice: Invoice, *, credit_side_income: bool
) -> list[LineSpec]:
    org = invoice.organization_id
    party = _party(invoice.client_id)
    receivables = await _key(session, org, "receivables")
    income = await _key(session, org, "service_income")
    # Income on the credit side for an invoice or debit note; a credit note turns every line around.
    # `_side(amount, debit)`: receivables are debited when income is credited, and the other way round.
    income_is_credit = credit_side_income
    lines = [LineSpec(receivables, **_side(to_decimal(invoice.grand_total), income_is_credit), dimensions=party)]

    stored = (await session.execute(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id).order_by(InvoiceLine.line_no)
    )).scalars().all()
    # Advance billing to be recognised later goes to deferred income, taken from the lines in order.
    to_defer = to_decimal(invoice.deferred_amount or 0)
    advance = {line.id for line in await deferred_income._advance_lines(session, invoice)} if to_defer else set()
    held = await _key(session, org, "deferred_income") if to_defer else None
    for line in stored:
        taxable = to_decimal(line.taxable_value)
        if taxable == ZERO:
            continue
        dims = {
            **party,
            **({"offering_id": line.offering_id} if line.offering_id else {}),
            **({"subscription_id": line.subscription_id} if line.subscription_id else {}),
            **({"work_unit_id": invoice.work_unit_id} if invoice.work_unit_id else {}),
        }
        later = ZERO
        if to_defer > ZERO and taxable > ZERO and (line.id in advance or invoice.doc_type == "credit_note"):
            later = min(taxable, to_defer)
            to_defer -= later
            lines.append(LineSpec(held, **_side(later, not income_is_credit), memo=line.description[:500], dimensions=dims))
        if taxable != later:
            lines.append(LineSpec(income, **_side(taxable - later, not income_is_credit), memo=line.description[:500], dimensions=dims))

    taxes: dict[str, Decimal] = defaultdict(lambda: ZERO)
    rows = (await session.execute(
        select(DocumentTaxLine).where(
            DocumentTaxLine.document_type == TAX_DOCUMENT, DocumentTaxLine.document_id == invoice.id
        )
    )).scalars().all()
    for tax in rows:
        if tax.behaviour in CHARGED_BEHAVIOURS:
            taxes[OUTPUT_ACCOUNT_KEYS.get((tax.return_box or "").lower(), OTHER_OUTPUT_KEY)] += to_decimal(tax.tax_amount)
    tax_dims = {**party, **({"gstin": invoice.supplier_gstin} if invoice.supplier_gstin else {})}
    for key, amount in taxes.items():
        if amount != ZERO:
            lines.append(LineSpec(await _key(session, org, key), **_side(amount, not income_is_credit), dimensions=tax_dims))

    round_off = to_decimal(invoice.round_off)
    if round_off != ZERO:
        lines.append(LineSpec(await _key(session, org, "round_off"), **_side(round_off, not income_is_credit), dimensions=party))
    return lines


async def sync_invoice(session: AsyncSession, invoice: Invoice, *, created_by: Optional[uuid.UUID] = None) -> None:
    """The invoice's, debit note's or credit note's entry, once it is issued."""
    desired: dict[str, Desired] = {}
    if (
        invoice.doc_type in POSTED_DOC_TYPES
        and invoice.status not in UNPOSTED_STATUSES
        and invoice.issue_date is not None
        and invoice.currency == BOOKS_CURRENCY
    ):
        if invoice.deferred_amount is None and not await current_entries(
            session, _source(invoice.organization_id, INVOICE, invoice.id)
        ):
            invoice.deferred_amount = await deferred_income.amount_to_defer(session, invoice)
        is_credit_note = invoice.doc_type == "credit_note"
        lines = await _invoice_lines(session, invoice, credit_side_income=not is_credit_note)
        kind = {"tax_invoice": "Invoice", "debit_note": "Debit note", "credit_note": "Credit note"}[invoice.doc_type]
        desired["issued"] = Desired(invoice.issue_date, lines, f"{kind} {invoice.invoice_no or ''}".strip()[:500])
    await sync_source(session, _source(invoice.organization_id, INVOICE, invoice.id), desired, created_by=created_by)


async def sync_payment(session: AsyncSession, payment: Payment, *, created_by: Optional[uuid.UUID] = None) -> None:
    """A payment received: into the received-in account, as the customer's advance until allocated."""
    org = payment.organization_id
    desired: dict[str, Desired] = {}
    amount = to_decimal(payment.amount)
    # A history payment (dated before the books start date) posts nothing.
    if (
        not payment.history_only
        and payment.status in ("confirmed", "partially_refunded")
        and payment.currency == BOOKS_CURRENCY
        and amount > ZERO
    ):
        party = _party(payment.client_id)
        # The project tags only the balance-sheet lines (the bank, TDS receivable, the customer's advance), which
        # never count as project income or cost; the bank charge, an expense, stays untagged.
        tagged = {**party, "work_unit_id": payment.work_unit_id} if payment.work_unit_id is not None else party
        charges = to_decimal(payment.charges)
        legacy_tds = to_decimal(payment.tds_amount)
        received_in = await money_account_id(session, org, payment.received_in_account_id)
        lines = [LineSpec(received_in, debit=amount - charges, dimensions=tagged)]
        if charges > ZERO:
            lines.append(LineSpec(await _key(session, org, "expense_bank_charges"), debit=charges, dimensions=party))
        if legacy_tds > ZERO:
            lines.append(LineSpec(await _key(session, org, "tds_receivable"), debit=legacy_tds, dimensions=tagged))
        lines.append(LineSpec(await _key(session, org, "customer_advances"), credit=amount + legacy_tds, dimensions=tagged))
        desired["received"] = Desired(payment.received_at.date(), lines, f"Payment {payment.receipt_no}"[:500])
    await sync_source(session, _source(org, PAYMENT, payment.id), desired, created_by=created_by)


async def sync_allocation(
    session: AsyncSession, payment: Payment, allocation: PaymentAllocation, *, created_by: Optional[uuid.UUID] = None
) -> None:
    """Part of a payment (plus what the customer withheld) settling an invoice."""
    org = payment.organization_id
    desired: dict[str, Desired] = {}
    if payment.currency == BOOKS_CURRENCY and not payment.history_only:
        party = _party(payment.client_id)
        cash, tds, gst_tds = (to_decimal(v) for v in (allocation.amount, allocation.tds_amount, allocation.gst_tds_amount))
        lines: list[LineSpec] = []
        if cash > ZERO:
            lines.append(LineSpec(await _key(session, org, "customer_advances"), debit=cash, dimensions=party))
        if tds > ZERO:
            lines.append(LineSpec(await _key(session, org, "tds_receivable"), debit=tds, dimensions=party))
        if gst_tds > ZERO:
            lines.append(LineSpec(await _key(session, org, "gst_tds_receivable"), debit=gst_tds, dimensions=party))
        settled = cash + tds + gst_tds
        if settled > ZERO:
            lines.append(LineSpec(await _key(session, org, "receivables"), credit=settled, dimensions=party))
            day = allocation.allocated_at.date() if allocation.allocated_at else payment.received_at.date()
            desired["applied"] = Desired(day, lines, f"Payment {payment.receipt_no} applied"[:500])
    await sync_source(session, _source(org, ALLOCATION, allocation.id), desired, created_by=created_by)


async def sync_write_off(
    session: AsyncSession, invoice: Invoice, write_off: InvoiceWriteOff, *, created_by: Optional[uuid.UUID] = None
) -> None:
    org = invoice.organization_id
    desired: dict[str, Desired] = {}
    amount = to_decimal(write_off.amount)
    if invoice.currency == BOOKS_CURRENCY and amount > ZERO:
        party = _party(invoice.client_id)
        desired["written_off"] = Desired(
            write_off.written_off_on,
            [
                LineSpec(await _key(session, org, "bad_debts"), debit=amount, memo=write_off.reason[:500], dimensions=party),
                LineSpec(await _key(session, org, "receivables"), credit=amount, dimensions=party),
            ],
            f"Written off: {invoice.invoice_no or ''}".strip()[:500],
        )
    await sync_source(session, _source(org, WRITE_OFF, write_off.id), desired, created_by=created_by)


async def entries_of(session: AsyncSession, organization_id: uuid.UUID, source_type: str, source_id: uuid.UUID) -> list:
    """The record's standing entries (its "posted to accounts" link)."""
    return (await standing_entries(session, organization_id, source_type, [source_id])).get(source_id, [])
