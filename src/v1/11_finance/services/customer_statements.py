"""
Customer statements of account: opening balance, chronological ledger of issued documents and
settlements, running balance, closing balance, ageing buckets at `to`, and PDF rendering.

One currency per statement; proformas, drafts, pending-approval and cancelled invoices are excluded.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.money import ZERO, round_money
from models.invoice import Invoice
from models.payment import Payment, PaymentAllocation, Refund
from models.receivables import InvoiceWriteOff, TdsReceivable
from schemas.statement import (
    CustomerStatement,
    StatementAgingBucket,
    StatementCustomerRef,
    StatementLine,
    StatementLineType,
)
from services import customers, pdf_render, revenue_client, settings_service

EXCLUDED_INVOICE_STATUSES = ("draft", "pending_approval", "cancelled")
STATEMENT_DOC_TYPES = ("tax_invoice", "debit_note", "credit_note")
RECEIVABLE_DOC_TYPES = ("tax_invoice", "debit_note")
COLLECTED_PAYMENT_STATUSES = ("confirmed", "partially_refunded", "refunded")
EXCLUDED_REFUND_STATUSES = ("failed", "cancelled")

TYPE_ORDER: dict[StatementLineType, int] = {
    "invoice": 1,
    "debit_note": 2,
    "credit_note": 3,
    "payment": 4,
    "tds": 5,
    "write_off": 6,
    "refund": 7,
}

AGING_DEFS = (
    ("current", "Current", None, 0),
    ("1_30", "1–30 days", 1, 30),
    ("31_60", "31–60 days", 31, 60),
    ("61_90", "61–90 days", 61, 90),
    ("90_plus", "90+ days", 91, None),
)


@dataclass(frozen=True)
class _RawEvent:
    event_date: date
    event_type: StatementLineType
    reference: Optional[str]
    description: str
    document_id: Optional[uuid.UUID]
    debit: Decimal
    credit: Decimal


def _dec(value, currency: str) -> Decimal:
    return round_money(Decimal(str(value or 0)), currency)


async def _available_currencies(
    session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID
) -> tuple[list[str], Optional[str]]:
    inv_rows = (
        await session.execute(
            select(func.upper(Invoice.currency), func.max(Invoice.issue_date), func.count())
            .where(
                Invoice.organization_id == org_id,
                Invoice.client_id == customer_id,
                Invoice.doc_type.in_(STATEMENT_DOC_TYPES),
                Invoice.status.notin_(EXCLUDED_INVOICE_STATUSES),
            )
            .group_by(func.upper(Invoice.currency))
        )
    ).all()
    pay_rows = (
        await session.execute(
            select(func.upper(Payment.currency))
            .where(
                Payment.organization_id == org_id,
                Payment.client_id == customer_id,
                Payment.status.in_(COLLECTED_PAYMENT_STATUSES),
                Payment.history_only.is_(False),
            )
            .distinct()
        )
    ).scalars().all()

    seen = {str(c) for c, _, _ in inv_rows if c} | {str(c) for c in pay_rows if c}
    default_cur = None
    if inv_rows:
        best = max(inv_rows, key=lambda r: (r[1] or date.min, int(r[2] or 0)))
        default_cur = str(best[0]) if best[0] else None
    elif pay_rows:
        default_cur = sorted(seen)[0] if seen else None
    return sorted(seen), default_cur


async def _collect_events(
    session: AsyncSession,
    org_id: uuid.UUID,
    customer_id: uuid.UUID,
    currency: str,
    to_date: date,
) -> tuple[list[_RawEvent], list[Invoice]]:
    events: list[_RawEvent] = []
    invoices = list(
        (await session.execute(
            select(Invoice).where(
                Invoice.organization_id == org_id,
                Invoice.client_id == customer_id,
                Invoice.doc_type.in_(STATEMENT_DOC_TYPES),
                Invoice.status.notin_(EXCLUDED_INVOICE_STATUSES),
                Invoice.issue_date.is_not(None),
                Invoice.issue_date <= to_date,
                func.upper(Invoice.currency) == currency,
            )
        )).scalars().all()
    )
    for inv in invoices:
        total = _dec(inv.grand_total, currency)
        if inv.doc_type == "credit_note":
            desc = f"Credit note {inv.invoice_no}" if inv.invoice_no else "Credit note"
            events.append(_RawEvent(inv.issue_date, "credit_note", inv.invoice_no, desc, inv.id, ZERO, total))
        elif inv.doc_type == "debit_note":
            desc = f"Debit note {inv.invoice_no}" if inv.invoice_no else "Debit note"
            events.append(_RawEvent(inv.issue_date, "debit_note", inv.invoice_no, desc, inv.id, total, ZERO))
        else:
            desc = f"Invoice {inv.invoice_no}" if inv.invoice_no else "Tax invoice"
            events.append(_RawEvent(inv.issue_date, "invoice", inv.invoice_no, desc, inv.id, total, ZERO))

    payments = list(
        (await session.execute(
            select(Payment).where(
                Payment.organization_id == org_id,
                Payment.client_id == customer_id,
                Payment.status.in_(COLLECTED_PAYMENT_STATUSES),
                Payment.history_only.is_(False),
                func.upper(Payment.currency) == currency,
            )
        )).scalars().all()
    )
    payment_by_id = {p.id: p for p in payments}
    for pmt in payments:
        pmt_date = pmt.received_at.date()
        if pmt_date > to_date:
            continue
        desc = f"Payment received ({pmt.method.replace('_', ' ')})"
        events.append(_RawEvent(pmt_date, "payment", pmt.receipt_no, desc, pmt.id, ZERO, _dec(pmt.amount, currency)))
        legacy_tds = _dec(pmt.tds_amount, currency)
        if legacy_tds > ZERO:
            events.append(_RawEvent(pmt_date, "tds", pmt.receipt_no, "TDS deducted", pmt.id, ZERO, legacy_tds))

    if payment_by_id:
        refunds = list(
            (await session.execute(
                select(Refund).where(
                    Refund.payment_id.in_(list(payment_by_id.keys())),
                    Refund.status.notin_(EXCLUDED_REFUND_STATUSES),
                )
            )).scalars().all()
        )
        for ref in refunds:
            ref_date = ref.created_at.date()
            if ref_date > to_date:
                continue
            pmt = payment_by_id[ref.payment_id]
            desc = f"Refund{f' ({ref.reason})' if ref.reason else ''}"
            events.append(_RawEvent(ref_date, "refund", ref.gateway_refund_id or pmt.receipt_no, desc, ref.id, _dec(ref.amount, currency), ZERO))

        # Per-allocation GST TDS has no TdsReceivable row.
        gst_tds_rows = (
            await session.execute(
                select(PaymentAllocation, Invoice.invoice_no)
                .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                .where(
                    PaymentAllocation.payment_id.in_(list(payment_by_id.keys())),
                    PaymentAllocation.gst_tds_amount > 0,
                )
            )
        ).all()
        for alloc, inv_no in gst_tds_rows:
            a_date = alloc.allocated_at.date()
            if a_date > to_date:
                continue
            events.append(_RawEvent(a_date, "tds", inv_no, "GST TDS deducted", alloc.invoice_id, ZERO, _dec(alloc.gst_tds_amount, currency)))

    tds_rows = (
        await session.execute(
            select(TdsReceivable)
            .join(Payment, Payment.id == TdsReceivable.payment_id)
            .where(
                TdsReceivable.organization_id == org_id,
                TdsReceivable.client_id == customer_id,
                TdsReceivable.deducted_on <= to_date,
                func.upper(Payment.currency) == currency,
            )
        )
    ).scalars().all()
    for tds in tds_rows:
        label = f"TDS deducted ({tds.section_code})" if tds.section_code else "TDS deducted"
        events.append(_RawEvent(tds.deducted_on, "tds", tds.certificate_no, label, tds.invoice_id or tds.id, ZERO, _dec(tds.amount, currency)))

    wo_rows = (
        await session.execute(
            select(InvoiceWriteOff, Invoice.invoice_no)
            .join(Invoice, Invoice.id == InvoiceWriteOff.invoice_id)
            .where(
                InvoiceWriteOff.organization_id == org_id,
                Invoice.organization_id == org_id,
                Invoice.client_id == customer_id,
                Invoice.doc_type.in_(RECEIVABLE_DOC_TYPES),
                Invoice.status.notin_(EXCLUDED_INVOICE_STATUSES),
                InvoiceWriteOff.written_off_on <= to_date,
                func.upper(Invoice.currency) == currency,
            )
        )
    ).all()
    for wo, inv_no in wo_rows:
        desc = f"Write-off{f' ({wo.reason})' if wo.reason else ''}"
        events.append(_RawEvent(wo.written_off_on, "write_off", inv_no, desc, wo.invoice_id, ZERO, _dec(wo.amount, currency)))

    return events, invoices


async def _aging_as_of(
    session: AsyncSession,
    org_id: uuid.UUID,
    invoices: list[Invoice],
    currency: str,
    as_of: date,
) -> list[StatementAgingBucket]:
    receivables = [inv for inv in invoices if inv.doc_type in RECEIVABLE_DOC_TYPES]
    inv_ids = [inv.id for inv in receivables]
    settled_by_inv: dict[uuid.UUID, Decimal] = {iid: ZERO for iid in inv_ids}

    if inv_ids:
        alloc_rows = (
            await session.execute(
                select(
                    PaymentAllocation.invoice_id,
                    PaymentAllocation.amount,
                    PaymentAllocation.tds_amount,
                    PaymentAllocation.gst_tds_amount,
                    PaymentAllocation.allocated_at,
                )
                .join(Payment, Payment.id == PaymentAllocation.payment_id)
                .where(
                    PaymentAllocation.invoice_id.in_(inv_ids),
                    Payment.organization_id == org_id,
                    Payment.status.in_(COLLECTED_PAYMENT_STATUSES),
                )
            )
        ).all()
        for iid, amt, tds, gst_tds, alloc_at in alloc_rows:
            if alloc_at.date() <= as_of:
                settled_by_inv[iid] += _dec(amt, currency) + _dec(tds, currency) + _dec(gst_tds, currency)

        cn_rows = (
            await session.execute(
                select(Invoice.original_invoice_id, Invoice.grand_total)
                .where(
                    Invoice.organization_id == org_id,
                    Invoice.original_invoice_id.in_(inv_ids),
                    Invoice.doc_type == "credit_note",
                    Invoice.status.notin_(EXCLUDED_INVOICE_STATUSES),
                    Invoice.issue_date.is_not(None),
                    Invoice.issue_date <= as_of,
                    func.upper(Invoice.currency) == currency,
                )
            )
        ).all()
        for orig_id, total in cn_rows:
            if orig_id in settled_by_inv:
                settled_by_inv[orig_id] += _dec(total, currency)

        wo_rows = (
            await session.execute(
                select(InvoiceWriteOff.invoice_id, InvoiceWriteOff.amount)
                .where(
                    InvoiceWriteOff.organization_id == org_id,
                    InvoiceWriteOff.invoice_id.in_(inv_ids),
                    InvoiceWriteOff.written_off_on <= as_of,
                )
            )
        ).all()
        for iid, amt in wo_rows:
            settled_by_inv[iid] += _dec(amt, currency)

    buckets: dict[str, list] = {k: [0, ZERO] for k, _, _, _ in AGING_DEFS}
    for inv in receivables:
        open_bal = round_money(_dec(inv.grand_total, currency) - settled_by_inv[inv.id], currency)
        if open_bal <= ZERO:
            continue
        late = (as_of - inv.due_date).days if inv.due_date else 0
        for key, _label, low, high in AGING_DEFS:
            if (low is None and late <= high) or (low is not None and late >= low and (high is None or late <= high)):
                buckets[key][0] += 1
                buckets[key][1] += open_bal
                break

    return [
        StatementAgingBucket(key=key, label=label, count=buckets[key][0], amount=round_money(buckets[key][1], currency))
        for key, label, _low, _high in AGING_DEFS
    ]


async def build_statement(
    session: AsyncSession,
    org_id: uuid.UUID,
    customer_id: uuid.UUID,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    currency: Optional[str] = None,
) -> CustomerStatement:
    client = await customers.get(session, org_id, customer_id)
    today = date.today()
    to_date = to_date or today
    from_date = from_date or to_date.replace(day=1)
    if to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")

    available, detected_cur = await _available_currencies(session, org_id, customer_id)
    org_cur = (await settings_service.default_currency(session, org_id)).upper()
    chosen_cur = (currency or detected_cur or org_cur).strip().upper()

    events, invoices = await _collect_events(session, org_id, customer_id, chosen_cur, to_date)
    events.sort(key=lambda e: (e.event_date, TYPE_ORDER[e.event_type], e.reference or "", str(e.document_id or "")))

    opening = ZERO
    in_period: list[_RawEvent] = []
    for ev in events:
        if ev.event_date < from_date:
            opening += ev.debit - ev.credit
        else:
            in_period.append(ev)

    opening = round_money(opening, chosen_cur)
    balance = opening
    total_debits = ZERO
    total_credits = ZERO
    lines: list[StatementLine] = []
    for ev in in_period:
        total_debits += ev.debit
        total_credits += ev.credit
        balance = round_money(balance + ev.debit - ev.credit, chosen_cur)
        lines.append(StatementLine(
            date=ev.event_date,
            type=ev.event_type,
            reference=ev.reference,
            description=ev.description,
            document_id=ev.document_id,
            debit=ev.debit,
            credit=ev.credit,
            balance=balance,
        ))

    aging = await _aging_as_of(session, org_id, invoices, chosen_cur, to_date)
    aging_total = round_money(sum((b.amount for b in aging), ZERO), chosen_cur)
    unapplied_credits = round_money(aging_total - balance, chosen_cur)

    return CustomerStatement(
        customer=StatementCustomerRef(
            id=client.id,
            code=client.code,
            name=client.name,
            legal_name=client.legal_name,
            gstin=client.gstin,
        ),
        currency=chosen_cur,
        available_currencies=available or [chosen_cur],
        from_date=from_date,
        to_date=to_date,
        opening_balance=opening,
        total_debits=round_money(total_debits, chosen_cur),
        total_credits=round_money(total_credits, chosen_cur),
        closing_balance=balance,
        lines=lines,
        aging=aging,
        aging_total=aging_total,
        unapplied_credits=unapplied_credits,
    )


def statement_filename(customer_name: str, from_date: date, to_date: date) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", customer_name).strip("-") or "customer"
    return f"statement-{safe_name}-{from_date.isoformat()}-{to_date.isoformat()}.pdf"


async def statement_pdf(
    session: AsyncSession,
    org_id: uuid.UUID,
    customer_id: uuid.UUID,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    currency: Optional[str] = None,
) -> tuple[bytes, str]:
    from finance import policies
    from finance.receivables import settlement
    from services import collection_service, upi

    statement = await build_statement(session, org_id, customer_id, from_date, to_date, currency)
    client = await customers.get(session, org_id, customer_id)
    org = await pdf_render.letterhead(session, org_id)
    revenue = revenue_client.current()
    images = pdf_render.LetterheadImages.from_json(await revenue.letterhead_images(org_id)) if revenue else None
    billing = await policies.load_settings(session, org_id)
    upi_qr = None
    if billing.upi_id and statement.currency.upper() == "INR" and statement.closing_balance > ZERO:
        open_invoices = list(
            (
                await session.execute(
                    select(Invoice).where(
                        Invoice.organization_id == org_id,
                        Invoice.client_id == customer_id,
                        Invoice.doc_type.in_(("tax_invoice", "debit_note")),
                        Invoice.status.in_(settlement.OPEN_STATUSES),
                        Invoice.balance_due > ZERO,
                        Invoice.issue_date <= statement.to_date,
                        func.upper(Invoice.currency) == "INR",
                    )
                )
            ).scalars().all()
        )
        net_open = await collection_service.amount_to_chase(session, open_invoices, billing.collections_on_net)
        payable = max(net_open - statement.unapplied_credits, ZERO)
        upi_qr = upi.make_upi_qr(
            billing.upi_id,
            billing.upi_payee_name or (org.name if org else None),
            payable,
            statement.currency,
            note=f"Statement {statement.to_date.isoformat()}",
        )
    html = pdf_render.statement_html(org, pdf_render.customer(client), statement, images=images, upi_qr=upi_qr)
    return await pdf_render.to_pdf(html), statement_filename(client.name, statement.from_date, statement.to_date)
