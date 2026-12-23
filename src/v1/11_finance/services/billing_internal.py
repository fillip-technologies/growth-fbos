"""
What the CRM (revenue) asks of billing (Money plan phase 2, `routes/internal_billing.py`).

- Quotations: tax worked out by the one engine here (P2-b), the tax setup as entries (quotation
  numbers and offering checks read it), and the registrations its PDFs print.
- Billing schedules stay with the CRM (P2-a): it asks for the draft invoice of a schedule line,
  once per line, and reads back what a contract has been invoiced.
- Every call carries the customer's billing view, which refreshes Money's copy first.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import to_decimal, round_money
from finance.tax.result import result_to_json
from finance.tax.store import load_entries, load_snapshot
from models.client_tax_profile import ClientTaxProfile
from models.customer import Customer
from models.invoice import Invoice, InvoiceLine
from models.payment import Payment, PaymentAllocation
from models.recurring import Subscription, SubscriptionItem
from models.tax_registration import OrgTaxRegistration
from schemas.internal_billing import (
    ContractTermSync,
    CustomerSync,
    EarnedInvoice,
    EarnedLine,
    InvoiceFacts,
    JourneyBilling,
    JourneyPayment,
    ReceivablesResponse,
    SearchHitList,
    SearchHitRow,
    RevenueLinesResponse,
    RevenueActualListResponse,
    RevenueActualRow,
    PlanInvoiceCreate,
    TaxCalculationCreate,
    TaxCalculationResult,
    TaxRegistrationRef,
    TaxSnapshotEntry,
    TaxSnapshotResponse,
)
from schemas.invoice import InvoiceResponse
from services import customers
from services.revenue_rules import BILLED_DOC_TYPES, NEGATIVE_DOC_TYPES, REVENUE_DOC_TYPES, UNISSUED_STATUSES
from services.summary_service import RECEIVABLE_STATUSES, _main_currency
from services.invoice_service import CustomerPo, DraftLine, InvoiceService, create_draft
from services.tax_service import DocumentLineSpec, calculate_document

CUSTOMER_FIELDS = ("code", "name", "legal_name", "client_type", "country", "state_code", "pan", "gstin", "status", "billing_address")


async def sync_customer(session: AsyncSession, body: CustomerSync):
    payload = body.model_dump(include=set(CUSTOMER_FIELDS) | {"id", "version"})
    return await customers.upsert(session, body.organization_id, payload)


async def calculate(session: AsyncSession, body: TaxCalculationCreate) -> TaxCalculationResult:
    client = await sync_customer(session, body.customer)
    specs = [
        DocumentLineSpec(
            line_no=line.line_no,
            quantity=line.quantity,
            unit_price=line.unit_price,
            discount_amount=line.discount_amount,
            discount_percent=line.discount_percent,
            category_code=line.category_code,
            legacy_rate=line.legacy_rate,
            classification_code=line.classification_code,
            price_includes_tax=line.price_includes_tax,
        )
        for line in body.lines
    ]
    calculation = await calculate_document(
        session, body.organization_id, client, specs, body.tax_point_date, body.document_type, body.currency,
        body.registration_id, body.place_of_supply,
    )
    return TaxCalculationResult(registration_id=calculation.registration.id, result=result_to_json(calculation.result))


async def snapshot(session: AsyncSession, organization_id: uuid.UUID, as_of: date) -> TaxSnapshotResponse:
    """The setup as entries; the first call starts it from the default packs, as billing's own first use does."""
    config = await load_snapshot(session, organization_id, as_of)
    rows = await load_entries(session, organization_id)
    return TaxSnapshotResponse(
        as_of=as_of,
        revision=config.revision,
        entries=[
            TaxSnapshotEntry(
                kind=row.kind, code=row.code, effective_from=row.effective_from, effective_to=row.effective_to,
                data=row.data or {},
            )
            for row in rows
        ],
    )


async def registrations(session: AsyncSession, organization_id: uuid.UUID) -> list[TaxRegistrationRef]:
    rows = await session.execute(
        select(OrgTaxRegistration)
        .where(OrgTaxRegistration.organization_id == organization_id)
        .order_by(OrgTaxRegistration.is_default.desc(), OrgTaxRegistration.legal_name)
    )
    today = date.today()
    return [
        TaxRegistrationRef(
            id=row.id, regime_code=row.regime_code, registration_no=row.registration_no, legal_name=row.legal_name,
            address=row.address, is_default=row.is_default, active_today=row.active_on(today),
        )
        for row in rows.scalars()
    ]


async def plan_invoice(
    session: AsyncSession, organization_id: uuid.UUID, schedule_line_id: uuid.UUID
) -> Optional[InvoiceResponse]:
    """The invoice drafted for a schedule line, if there is one."""
    existing = await session.scalar(
        select(Invoice.id).where(Invoice.organization_id == organization_id, Invoice.schedule_line_id == schedule_line_id)
    )
    return None if existing is None else await InvoiceService.get_invoice(session, existing, organization_id)


async def draft_from_plan(session: AsyncSession, body: PlanInvoiceCreate) -> tuple[InvoiceResponse, bool]:
    """The schedule line's draft invoice, and whether it was made now (False: drafted before)."""
    existing = await plan_invoice(session, body.organization_id, body.schedule_line_id)
    if existing is not None:
        return existing, False
    client = await sync_customer(session, body.customer)
    drafted = [
        DraftLine(
            description=line.description,
            offering_id=line.offering_id,
            subscription_id=line.subscription_id,
            spec=DocumentLineSpec(
                line_no=position,
                quantity=line.quantity,
                unit_price=line.unit_price,
                discount_amount=line.discount_amount,
                category_code=line.category_code,
                legacy_rate=line.legacy_rate,
                classification_code=line.classification_code,
            ),
        )
        for position, line in enumerate(body.lines, start=1)
    ]
    period = (
        (body.service_period_start, body.service_period_end)
        if body.service_period_start and body.service_period_end
        else None
    )
    invoice = await create_draft(
        session, body.organization_id, body.user_id, client, drafted, contract_id=body.contract_id,
        due_date=body.due_date, schedule_line_id=body.schedule_line_id, currency=body.currency,
        service_period=period, customer_po=CustomerPo(body.customer_po_number, body.customer_po_date),
    )
    return invoice, True


async def contract_invoices(
    session: AsyncSession, organization_id: uuid.UUID, contract_ids: list[uuid.UUID], with_notes: bool = True
) -> list[InvoiceFacts]:
    """Every invoice made on the contracts and, with `with_notes`, every note of those invoices."""
    if not contract_ids:
        return []
    rows = list((await session.execute(
        select(Invoice).where(Invoice.organization_id == organization_id, Invoice.contract_id.in_(contract_ids))
    )).scalars().all())
    if with_notes and rows:
        ids = [row.id for row in rows]
        known = set(ids)
        notes = (await session.execute(
            select(Invoice).where(
                Invoice.organization_id == organization_id,
                Invoice.original_invoice_id.in_(ids),
            )
        )).scalars().all()
        rows.extend(note for note in notes if note.id not in known)
    return [_facts(row) for row in rows]


def _facts(invoice: Invoice) -> InvoiceFacts:
    created: Optional[date] = invoice.created_at.date() if invoice.created_at else None
    return InvoiceFacts(
        id=invoice.id, invoice_no=invoice.invoice_no, doc_type=invoice.doc_type, status=invoice.status,
        client_id=invoice.client_id, contract_id=invoice.contract_id, original_invoice_id=invoice.original_invoice_id,
        schedule_line_id=invoice.schedule_line_id, service_period_start=invoice.service_period_start,
        issue_date=invoice.issue_date, created_on=created, currency=invoice.currency,
        taxable_total=to_decimal(invoice.taxable_total), grand_total=to_decimal(invoice.grand_total),
        amount_settled=to_decimal(invoice.amount_settled), balance_due=to_decimal(invoice.balance_due),
    )


async def revenue_actuals(
    session: AsyncSession, organization_id: uuid.UUID, from_date: date, to_date: date
) -> RevenueActualListResponse:
    documents = (await session.execute(
        select(Invoice)
        .where(
            Invoice.organization_id == organization_id,
            Invoice.doc_type.in_(REVENUE_DOC_TYPES),
            Invoice.status.not_in(UNISSUED_STATUSES),
            Invoice.issue_date >= from_date,
            Invoice.issue_date <= to_date,
        )
        .order_by(Invoice.issue_date, Invoice.id)
    )).scalars().all()
    return RevenueActualListResponse(data=[
        RevenueActualRow(
            id=doc.id,
            doc_type=doc.doc_type,
            occurred_on=doc.issue_date,
            amount=float(-doc.taxable_total if doc.doc_type == "credit_note" else doc.taxable_total),
            currency=doc.currency,
        )
        for doc in documents
    ])


HOME_COUNTRY = "IN"


def _sign(doc_type: str):
    return -1 if doc_type in NEGATIVE_DOC_TYPES else 1


async def revenue_lines(
    session: AsyncSession, organization_id: uuid.UUID, from_date: date, to_date: date
) -> RevenueLinesResponse:
    """Issued revenue documents of the window and their lines, signed (credit notes negative), before tax."""
    currency, mixed = await _main_currency(session, Invoice, organization_id, Invoice.doc_type.in_(REVENUE_DOC_TYPES))
    rows = (await session.execute(
        select(Invoice, Customer.country, ClientTaxProfile.country)
        .outerjoin(Customer, Customer.id == Invoice.client_id)
        .outerjoin(ClientTaxProfile, ClientTaxProfile.client_id == Invoice.client_id)
        .where(
            Invoice.organization_id == organization_id,
            Invoice.doc_type.in_(REVENUE_DOC_TYPES),
            Invoice.status.not_in(UNISSUED_STATUSES),
            Invoice.issue_date >= from_date,
            Invoice.issue_date <= to_date,
        )
        .order_by(Invoice.issue_date, Invoice.id)
    )).all()
    invoices = [
        EarnedInvoice(
            id=invoice.id, doc_type=invoice.doc_type, issue_date=invoice.issue_date, client_id=invoice.client_id,
            contract_id=invoice.contract_id, work_unit_id=invoice.work_unit_id, place_of_supply=invoice.place_of_supply,
            currency=invoice.currency, taxable_total=_sign(invoice.doc_type) * to_decimal(invoice.taxable_total),
            country=(profile_country or customer_country or HOME_COUNTRY).upper(),
        )
        for invoice, customer_country, profile_country in rows
    ]
    signs = {invoice.id: _sign(invoice.doc_type) for invoice in invoices}
    lines: list[EarnedLine] = []
    if signs:
        found = (await session.execute(
            select(InvoiceLine).where(InvoiceLine.invoice_id.in_(list(signs))).order_by(InvoiceLine.invoice_id, InvoiceLine.line_no)
        )).scalars().all()
        lines = [
            EarnedLine(
                invoice_id=line.invoice_id, offering_id=line.offering_id,
                quantity=signs[line.invoice_id] * to_decimal(line.quantity),
                taxable_value=signs[line.invoice_id] * to_decimal(line.taxable_value),
            )
            for line in found
        ]
    return RevenueLinesResponse(currency=currency, mixed_currencies=mixed, invoices=invoices, lines=lines)


async def receivables(session: AsyncSession, organization_id: uuid.UUID, today: date) -> ReceivablesResponse:
    """What customers owe (tax invoices and debit notes still open), and the part past its due date."""
    currency, _ = await _main_currency(session, Invoice, organization_id, Invoice.doc_type.in_(REVENUE_DOC_TYPES))
    owed = (
        Invoice.organization_id == organization_id,
        Invoice.doc_type.in_(BILLED_DOC_TYPES),
        Invoice.status.in_(RECEIVABLE_STATUSES),
        Invoice.balance_due > 0,
    )
    balance = func.coalesce(func.sum(Invoice.balance_due), 0)
    outstanding = (await session.execute(select(balance).where(*owed))).scalar() or 0
    overdue = (await session.execute(select(balance).where(*owed, Invoice.due_date < today))).scalar() or 0
    return ReceivablesResponse(
        currency=currency, outstanding=round_money(to_decimal(outstanding), currency), overdue=round_money(to_decimal(overdue), currency),
    )


async def journey_billing(
    session: AsyncSession, organization_id: uuid.UUID, contract_ids: list[uuid.UUID], invoice_id: Optional[uuid.UUID],
) -> JourneyBilling:
    """The invoices made on the contracts (plus `invoice_id`), oldest issued first, drafts last, and
    the payments allocated to them with how much of each went to them."""
    invoices: list[Invoice] = []
    if contract_ids:
        invoices = list((await session.execute(
            select(Invoice)
            .where(Invoice.organization_id == organization_id, Invoice.contract_id.in_(contract_ids))
            .order_by(Invoice.issue_date.is_(None), Invoice.issue_date.asc(), Invoice.created_at.asc())
        )).scalars())
    if invoice_id is not None and all(row.id != invoice_id for row in invoices):
        asked = await session.get(Invoice, invoice_id)
        if asked is not None and asked.organization_id == organization_id:
            invoices.append(asked)
    applied: dict[uuid.UUID, Decimal] = {}
    payments: dict[uuid.UUID, Payment] = {}
    if invoices:
        rows = (await session.execute(
            select(PaymentAllocation, Payment)
            .join(Payment, Payment.id == PaymentAllocation.payment_id)
            .where(Payment.organization_id == organization_id, PaymentAllocation.invoice_id.in_([row.id for row in invoices]))
            .order_by(Payment.received_at.asc())
        )).all()
        for allocation, payment in rows:
            applied[payment.id] = applied.get(payment.id, Decimal(0)) + to_decimal(allocation.amount) + to_decimal(allocation.tds_amount)
            payments[payment.id] = payment
    return JourneyBilling(
        invoices=[_facts(row) for row in invoices],
        payments=[
            JourneyPayment(
                id=payment.id, receipt_no=payment.receipt_no, method=payment.method, status=payment.status,
                currency=payment.currency, received_on=payment.received_at.date() if payment.received_at else None,
                applied=applied[payment_id],
            )
            for payment_id, payment in payments.items()
        ],
    )


def _like(column, term: str):
    return func.lower(column).contains(term, autoescape=True)


async def search_hits(
    session: AsyncSession, organization_id: uuid.UUID, q: str, kinds: list[str], limit: int
) -> SearchHitList:
    """Invoices by number and payments by receipt or bank reference, newest first (the CRM's one search)."""
    term = q.strip().lower()
    hits: list[SearchHitRow] = []
    if "invoice" in kinds:
        rows = await session.execute(
            select(Invoice, Customer.name)
            .outerjoin(Customer, Customer.id == Invoice.client_id)
            .where(Invoice.organization_id == organization_id, _like(Invoice.invoice_no, term))
            .order_by(Invoice.issue_date.desc())
            .limit(limit)
        )
        hits += [
            SearchHitRow(type="invoice", id=row.id, title=row.invoice_no, subtitle=name, status=row.status,
                         amount=to_decimal(row.grand_total), currency=row.currency)
            for row, name in rows.all()
        ]
    if "payment" in kinds:
        rows = await session.execute(
            select(Payment, Customer.name)
            .outerjoin(Customer, Customer.id == Payment.client_id)
            .where(Payment.organization_id == organization_id, (_like(Payment.receipt_no, term) | _like(Payment.bank_reference, term)))
            .order_by(Payment.received_at.desc())
            .limit(limit)
        )
        hits += [
            SearchHitRow(type="payment", id=row.id, title=row.receipt_no, subtitle=name, status=row.status,
                         amount=to_decimal(row.amount), currency=row.currency)
            for row, name in rows.all()
        ]
    return SearchHitList(data=hits)


_CONTRACT_STATUS_MAP = {
    "active": "active",
    "completed": "expired",
    "expired": "expired",
    "terminated": "cancelled",
    "cancelled": "cancelled",
    "paused": "paused",
}


async def sync_contract_term(session: AsyncSession, body: ContractTermSync) -> tuple[Subscription, bool]:
    """Idempotent version-ordered upsert of a Revenue recurring payment term (P5-a)."""
    await sync_customer(session, body.customer)
    existing = await session.get(Subscription, body.id)
    if existing is not None:
        if existing.organization_id != body.organization_id:
            from exceptions import SubscriptionNotFoundError

            raise SubscriptionNotFoundError(str(body.id))
        if existing.version >= body.version:
            return existing, False
        sub = existing
    else:
        sub = Subscription(
            id=body.id,
            organization_id=body.organization_id,
            customer_id=body.customer.id,
            source="contract_term",
            billing="contract",
            contract_id=body.contract_id,
            name=body.name,
            version=body.version,
        )
        session.add(sub)

    period = body.period if body.period in ("month", "quarter", "half_year", "year", "other", "one_time") else "month"
    mapped_status = _CONTRACT_STATUS_MAP.get(body.status, "paused")
    sub.customer_id = body.customer.id
    sub.source = "contract_term"
    sub.billing = "contract"
    sub.contract_id = body.contract_id
    sub.name = body.name[:255]
    sub.currency = (body.currency or "INR").upper()[:3]
    sub.period = period
    sub.bill_timing = body.bill_timing if body.bill_timing in ("advance", "arrears") else "advance"
    sub.prorate_first_period = bool(body.prorate_first_period)
    sub.start_date = body.start_date
    sub.end_date = body.end_date
    sub.renewal_date = body.end_date
    sub.status = mapped_status
    sub.managed_by = "us"
    sub.attributes = {
        **(body.attributes or {}),
        "fee_type": body.fee_type or "fixed",
        "fee_percent": str(body.fee_percent) if body.fee_percent is not None else None,
        "minimum_fee": str(body.minimum_fee) if body.minimum_fee is not None else None,
    }
    sub.version = body.version
    await session.flush()

    old_items = (
        await session.execute(select(SubscriptionItem).where(SubscriptionItem.subscription_id == sub.id))
    ).scalars().all()
    for item in old_items:
        await session.delete(item)
    await session.flush()

    item_price = to_decimal(body.amount) if (body.fee_type or "fixed") == "fixed" else to_decimal(body.minimum_fee)
    session.add(
        SubscriptionItem(
            subscription_id=sub.id,
            line_no=1,
            offering_id=body.offering_id,
            description=(body.description or body.name)[:500],
            quantity=Decimal("1.000"),
            unit_price=round_money(item_price, sub.currency),
        )
    )
    await session.flush()
    return sub, True


async def delete_contract_term(session: AsyncSession, organization_id: uuid.UUID, term_id: uuid.UUID) -> None:
    sub = await session.get(Subscription, term_id)
    if sub is not None and sub.organization_id == organization_id and sub.source == "contract_term":
        await session.delete(sub)
        await session.flush()
