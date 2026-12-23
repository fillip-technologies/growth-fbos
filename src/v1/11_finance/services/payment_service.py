import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AllocationClientMismatchError,
    AllocationExceedsPaymentError,
    InvoiceNotFoundError,
    InvoiceNotIssuedError,
    InvoiceOverallocatedError,
    PaymentNotFoundError,
    PreconditionRequiredError,
    ValidationFailedError,
    VersionConflictError,
)
from finance.fiscal import fiscal_year_of
from finance.money import ZERO, as_float, to_decimal
from finance.numbering import next_document_number
from finance.receivables import settlement
from finance.tax.store import load_snapshot
from models.customer import Client
from models.client_tax_profile import ClientTaxProfile
from models.invoice import Invoice
from models.ledger import LedgerAccount
from models.payment import Payment, PaymentAllocation
from models.receivables import TdsReceivable
from models.tax_config import TaxConfigEntry
from models.tax_registration import OrgTaxRegistration
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.common import ClientRef
from schemas.payment import (
    AllocationBatch,
    PaymentAllocationInput,
    PaymentAllocationResponse,
    PaymentCreate,
    PaymentResponse,
    PaymentUpdate,
)
from services import (
    bank_transactions,
    books_start,
    chart_of_accounts,
    customers,
    ledger_postings,
    org_fiscal,
    payment_projects,
    sales_postings,
)
from services.delivery_client import DeliveryClient
from schemas.finance import LedgerEntryRef
from services.list_search import contains, customer_matches, search_term
from services.pagination import count_rows, page_offset


def format_payment_response(
    payment: Payment,
    client: Client,
    allocations_with_invoices: List[tuple[PaymentAllocation, Optional[str]]],
) -> PaymentResponse:
    currency = payment.currency
    alloc_responses = [
        PaymentAllocationResponse(
            invoice_id=alloc.invoice_id,
            invoice_no=inv_no,
            amount=Money(amount=float(alloc.amount), currency=currency),
            tds_amount=Money(amount=float(alloc.tds_amount or 0), currency=currency),
            tds_section_code=alloc.tds_section_code,
            gst_tds_amount=Money(amount=float(alloc.gst_tds_amount or 0), currency=currency),
            allocated_at=alloc.allocated_at,
        )
        for alloc, inv_no in allocations_with_invoices
    ]
    withheld = to_decimal(payment.tds_amount) + sum(
        (to_decimal(alloc.tds_amount) for alloc, _ in allocations_with_invoices), ZERO
    )

    return PaymentResponse(
        id=payment.id,
        code=payment.receipt_no,
        client=ClientRef(id=client.id, name=client.name),
        received_on=payment.received_at.date() if payment.received_at else date.today(),
        amount=Money(amount=float(payment.amount), currency=payment.currency),
        method=payment.method,
        gateway=payment.gateway,
        gateway_payment_id=payment.gateway_payment_id,
        bank_reference=payment.bank_reference,
        tds_amount=Money(amount=as_float(withheld), currency=payment.currency),
        unallocated_amount=Money(amount=float(payment.unapplied_amount), currency=payment.currency),
        status=payment.status if payment.status in ("pending", "confirmed", "failed", "refunded", "partially_refunded") else "confirmed",
        allocations=alloc_responses,
        received_in_account_id=payment.received_in_account_id,
        work_unit_id=payment.work_unit_id,
        history_only=bool(payment.history_only),
        version=payment.version,
    )


async def _single_active_gateway_account(session: AsyncSession, org_id: uuid.UUID) -> Optional[uuid.UUID]:
    """P3-h / R5.2: sole active custom gateway account, else template 1020 (if active), else None."""
    await chart_of_accounts.ensure_chart(session, org_id)
    rows = (
        await session.execute(
            select(LedgerAccount.id, LedgerAccount.is_system).where(
                LedgerAccount.organization_id == org_id,
                LedgerAccount.account_type == "asset",
                LedgerAccount.sub_type == "gateway",
                LedgerAccount.is_active.is_(True),
            )
        )
    ).all()
    custom = [acct_id for acct_id, is_system in rows if not is_system]
    system = [acct_id for acct_id, is_system in rows if is_system]
    if len(custom) == 1:
        return custom[0]
    if len(custom) == 0 and system:
        return system[0]
    return None


async def _payment_warnings(session: AsyncSession, payment: Payment) -> list[str]:
    """P3-g: warn when a gateway payment carries charges and lands in a gateway account."""
    if payment.method != "gateway" or to_decimal(payment.charges) <= ZERO:
        return []
    if payment.received_in_account_id is None:
        return []
    acct = await session.get(LedgerAccount, payment.received_in_account_id)
    if acct is not None and acct.sub_type == "gateway":
        return ["charges_with_gateway_account"]
    return []


async def _with_entries(session: AsyncSession, payment: Payment, response: PaymentResponse) -> PaymentResponse:
    """The payment's "posted to accounts" links: its receipt and each allocation."""
    org = payment.organization_id
    entries = await sales_postings.entries_of(session, org, sales_postings.PAYMENT, payment.id)
    for allocation_id in (await session.execute(
        select(PaymentAllocation.id).where(PaymentAllocation.payment_id == payment.id)
    )).scalars():
        entries += await sales_postings.entries_of(session, org, sales_postings.ALLOCATION, allocation_id)
    response.ledger_entries = [LedgerEntryRef.model_validate(entry) for entry in sorted(entries, key=lambda e: (e.entry_date, e.entry_no))]
    response.warnings = await _payment_warnings(session, payment)
    return response


# Documents a payment can settle: issued invoices and debit notes that still have a balance.
PAYABLE_DOC_TYPES = ("tax_invoice", "debit_note")


async def _check_allocatable(session: AsyncSession, org_id: uuid.UUID, payment: Payment, allocated_at: datetime) -> None:
    """History payments settle nothing, and nothing may be settled on a day before the books start."""
    if payment.history_only:
        raise ValidationFailedError(
            "allocations", "This payment is from before the books start date, so it cannot be allocated to invoices"
        )
    start = await books_start.start_date(session, org_id)
    if books_start.is_history(start, allocated_at.date()):
        raise ValidationFailedError(
            "allocations", f"An allocation cannot be dated before the books start date ({start.isoformat()})"
        )


async def _apply_allocation(
    session: AsyncSession,
    org_id: uuid.UUID,
    payment: Payment,
    allocation_input: PaymentAllocationInput,
    allocated_at: datetime,
) -> tuple[PaymentAllocation, Optional[str]]:
    """
    Settle an invoice with cash from the payment plus what the customer withheld for it.
    Withheld income tax becomes a TDS receivable: owed by the government until claimed.
    """
    await _check_allocatable(session, org_id, payment, allocated_at)
    inv = await session.get(Invoice, allocation_input.invoice_id)
    if not inv or inv.organization_id != org_id:
        raise InvoiceNotFoundError(str(allocation_input.invoice_id))
    if inv.client_id != payment.client_id:
        raise AllocationClientMismatchError()
    if inv.doc_type not in PAYABLE_DOC_TYPES or inv.status not in settlement.OPEN_STATUSES:
        raise InvoiceNotIssuedError(inv.status)

    cash = to_decimal(allocation_input.amount.amount)
    tds = to_decimal(allocation_input.tds_amount.amount) if allocation_input.tds_amount else ZERO
    gst_tds = to_decimal(allocation_input.gst_tds_amount.amount) if allocation_input.gst_tds_amount else ZERO
    settled = cash + tds + gst_tds
    if settled > to_decimal(inv.balance_due):
        raise InvoiceOverallocatedError(float(inv.balance_due), float(settled))
    if cash > to_decimal(payment.unapplied_amount):
        raise AllocationExceedsPaymentError(float(payment.unapplied_amount), float(cash))

    settlement.apply_settlement(inv, settled)
    section_code = allocation_input.tds_section_code
    if tds > ZERO and section_code is None:
        profile = await session.get(ClientTaxProfile, payment.client_id)
        section_code = profile.tds_section_code if profile else None
    allocation = PaymentAllocation(
        payment_id=payment.id, invoice_id=inv.id, amount=cash, tds_amount=tds, tds_section_code=section_code,
        gst_tds_amount=gst_tds, allocated_at=allocated_at,
    )
    session.add(allocation)
    await session.flush()
    payment.unapplied_amount = to_decimal(payment.unapplied_amount) - cash
    if tds > ZERO:
        await _record_tds_receivable(session, org_id, payment, inv, allocation, tds, section_code, allocated_at.date())
    from services import payment_links

    await payment_links.cancel_for_balance_change(
        session,
        org_id,
        inv.id,
        reason="paid" if to_decimal(inv.balance_due) <= ZERO else "balance_changed",
    )
    await sales_postings.sync_allocation(session, payment, allocation, created_by=payment.recorded_by)
    return allocation, inv.invoice_no


async def _record_tds_receivable(
    session: AsyncSession,
    org_id: uuid.UUID,
    payment: Payment,
    invoice: Invoice,
    allocation: PaymentAllocation,
    amount: Decimal,
    section_code: Optional[str],
    deducted_on: date,
) -> None:
    snapshot = await load_snapshot(session, org_id, deducted_on)
    section = snapshot.withholding_section(section_code) if section_code else None
    registration = await session.get(OrgTaxRegistration, invoice.tax_registration_id) if invoice.tax_registration_id else None
    regime_entry = snapshot.find("regime", registration.regime_code) if registration else None
    fiscal_year = fiscal_year_of(deducted_on, await org_fiscal.document_fiscal_year_start(org_id, regime_entry.data if regime_entry else None))  # type: ignore[arg-type]
    session.add(TdsReceivable(
        organization_id=org_id, client_id=payment.client_id, payment_id=payment.id, allocation_id=allocation.id,
        invoice_id=invoice.id, section_code=section[0] if section else section_code,
        statute_ref=section[1].statute_ref if section else None, amount=amount, deducted_on=deducted_on,
        fiscal_year=fiscal_year.label, quarter=fiscal_year.quarter_of(deducted_on),
    ))


class ReceiptNumbering:
    """
    For recording many payments in one go: the tax setup a receipt number is built from is read once per
    date, and the fiscal year start once, instead of once per payment.
    """

    def __init__(self) -> None:
        self.snapshots: dict[date, object] = {}
        self.fiscal_year_start: Optional[str] = None
        self.earliest_format: Optional[date] = None


async def _history_snapshot(session: AsyncSession, org_id: uuid.UUID, snapshot, numbering: Optional[ReceiptNumbering]):
    """
    The receipt format starts on a date (the tax setup's first day). A history payment older than that is numbered
    with the earliest format there is; the number still carries the payment's own year.
    """
    if snapshot.series_template("payment_receipt") is not None:
        return snapshot
    earliest = numbering.earliest_format if numbering is not None else None
    if earliest is None:
        earliest = await session.scalar(
            select(func.min(TaxConfigEntry.effective_from)).where(
                TaxConfigEntry.organization_id == org_id,
                TaxConfigEntry.kind == "series_template",
                TaxConfigEntry.code == "payment_receipt",
            )
        )
        if numbering is not None:
            numbering.earliest_format = earliest
    return await load_snapshot(session, org_id, earliest) if earliest is not None else snapshot


async def receipt_format_exists(session: AsyncSession, org_id: uuid.UUID, day: date) -> bool:
    """Whether a payment dated `day` that is posted (not history) can be given a receipt number."""
    return (await load_snapshot(session, org_id, day)).series_template("payment_receipt") is not None


async def _receipt_number(
    session: AsyncSession, org_id: uuid.UUID, received_on: date, numbering: Optional[ReceiptNumbering] = None,
    history: bool = False,
) -> str:
    if numbering is not None and received_on in numbering.snapshots:
        snapshot = numbering.snapshots[received_on]
    else:
        snapshot = await load_snapshot(session, org_id, received_on)
        if history:
            snapshot = await _history_snapshot(session, org_id, snapshot, numbering)
        if numbering is not None:
            numbering.snapshots[received_on] = snapshot
    if numbering is not None and numbering.fiscal_year_start is not None:
        fiscal_start = numbering.fiscal_year_start
    else:
        fiscal_start = await org_fiscal.document_fiscal_year_start(org_id, None)
        if numbering is not None:
            numbering.fiscal_year_start = fiscal_start

    async def numbers_used() -> list[str]:
        rows = await session.execute(select(Payment.receipt_no).where(Payment.organization_id == org_id))
        return list(rows.scalars().all())

    _, number = await next_document_number(
        session, org_id, "payment_receipt", received_on, snapshot, fiscal_start, numbers_used
    )
    return number


class PaymentService:
    @staticmethod
    async def list_payments(
        session: AsyncSession,
        org_id: uuid.UUID,
        client_id: Optional[uuid.UUID] = None,
        received_from: Optional[date] = None,
        received_to: Optional[date] = None,
        unallocated: Optional[bool] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        q: Optional[str] = None,
    ) -> PageResponse[PaymentResponse]:
        query = (
            select(Payment, Client)
            .join(Client, Client.id == Payment.client_id)
            .where(Payment.organization_id == org_id)
        )
        term = search_term(q)
        if term:
            query = query.where(or_(contains(term, Payment.receipt_no, Payment.bank_reference), customer_matches(term)))

        if client_id:
            query = query.where(Payment.client_id == client_id)
        if received_from:
            query = query.where(Payment.received_at >= datetime.combine(received_from, datetime.min.time()))
        if received_to:
            query = query.where(Payment.received_at <= datetime.combine(received_to, datetime.max.time()))
        if unallocated:
            query = query.where(Payment.unapplied_amount > 0)

        total = None
        if page is not None:
            total = await count_rows(session, query)
            query = query.offset(page_offset(page, limit))
        elif cursor:
            c_data = decode_cursor(cursor)
            if "last_id" in c_data:
                query = query.where(Payment.id > uuid.UUID(c_data["last_id"]))

        query = query.order_by(Payment.id.asc()).limit(limit + 1)
        res = await session.execute(query)
        rows = list(res.all())

        has_more = len(rows) > limit
        data_rows = rows[:limit]

        next_cursor = None
        if has_more and data_rows:
            next_cursor = encode_cursor({"last_id": str(data_rows[-1][0].id)})

        items_resp = []
        for payment, client in data_rows:
            alloc_query = (
                select(PaymentAllocation, Invoice.invoice_no)
                .outerjoin(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                .where(PaymentAllocation.payment_id == payment.id)
            )
            alloc_res = await session.execute(alloc_query)
            allocs = list(alloc_res.all())
            items_resp.append(format_payment_response(payment, client, allocs))

        return PageResponse(
            data=items_resp,
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    @staticmethod
    async def get_payment(session: AsyncSession, payment_id: uuid.UUID, org_id: uuid.UUID) -> PaymentResponse:
        payment = await session.get(Payment, payment_id)
        if not payment or payment.organization_id != org_id:
            raise PaymentNotFoundError(str(payment_id))
        client = await customers.get(session, org_id, payment.client_id)
        allocations = await session.execute(
            select(PaymentAllocation, Invoice.invoice_no)
            .outerjoin(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .where(PaymentAllocation.payment_id == payment.id)
        )
        return await _with_entries(session, payment, format_payment_response(payment, client, list(allocations.all())))

    @staticmethod
    async def record_payment(
        session: AsyncSession,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: PaymentCreate,
        *,
        refresh_customer: bool = True,
        external_ref: Optional[str] = None,
        numbering: Optional[ReceiptNumbering] = None,
        respond: bool = True,
    ) -> PaymentResponse:
        """`respond=False` (the payment import) returns the saved Payment, without building the response."""
        client = (
            await customers.fresh(session, org_id, payload.client_id)
            if refresh_customer
            else await customers.get(session, org_id, payload.client_id)
        )
        received_in_id = payload.received_in_account_id
        if received_in_id is not None:
            await chart_of_accounts.money_account(session, org_id, received_in_id, "received_in_account_id")
        elif payload.method == "gateway":
            received_in_id = await _single_active_gateway_account(session, org_id)

        start = await books_start.start_date(session, org_id)
        history = books_start.is_history(start, payload.received_on)
        if history and payload.allocations:
            raise ValidationFailedError(
                "allocations",
                f"This payment is dated before the books start date ({start.isoformat()}), so it cannot be allocated to invoices",
            )
        code = await _receipt_number(session, org_id, payload.received_on, numbering, history)
        legacy_tds = to_decimal(payload.tds_amount.amount) if payload.tds_amount else ZERO
        amount = to_decimal(payload.amount.amount)
        total_funds = amount + legacy_tds
        charges = ZERO
        if payload.charges is not None:
            if payload.charges.currency != payload.amount.currency:
                raise ValidationFailedError("charges", "must be in the same currency as the payment amount")
            charges = to_decimal(payload.charges.amount)
            if charges < ZERO:
                raise ValidationFailedError("charges", "cannot be negative")
            if charges >= amount:
                raise ValidationFailedError("charges", "must be less than the payment amount")

        payment = Payment(
            organization_id=org_id,
            client_id=client.id,
            receipt_no=code,
            amount=payload.amount.amount,
            currency=payload.amount.currency,
            method=payload.method,
            gateway=payload.gateway,
            gateway_payment_id=payload.gateway_payment_id,
            bank_reference=payload.bank_reference,
            charges=charges,
            tds_amount=legacy_tds,
            unapplied_amount=ZERO if history else total_funds,
            history_only=history,
            status="confirmed",
            recorded_by=user_id,
            received_at=datetime.combine(payload.received_on, datetime.min.time()),
            received_in_account_id=received_in_id,
            work_unit_id=payload.work_unit_id,
            external_ref=external_ref,
        )
        session.add(payment)
        await session.flush()
        await sales_postings.sync_payment(session, payment, created_by=user_id)

        # Handle immediate allocations if provided
        persisted_allocations = []
        if payload.allocations:
            for alloc_in in payload.allocations:
                # Allocations recorded with the payment default to its received date.
                allocated_at = datetime.combine(alloc_in.allocated_on or payload.received_on, datetime.min.time())
                persisted_allocations.append(await _apply_allocation(session, org_id, payment, alloc_in, allocated_at))

        await session.flush()
        if not respond:
            return payment  # type: ignore[return-value]
        return await _with_entries(session, payment, format_payment_response(payment, client, persisted_allocations))

    @staticmethod
    async def update_payment(
        session: AsyncSession,
        payment_id: uuid.UUID,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: PaymentUpdate,
        if_match: Optional[str],
        delivery: Optional[DeliveryClient],
    ) -> PaymentResponse:
        """Set, change or clear the project a payment was received for (the books follow it)."""
        payment = await session.get(Payment, payment_id)
        if not payment or payment.organization_id != org_id:
            raise PaymentNotFoundError(str(payment_id))
        if if_match is None:
            raise PreconditionRequiredError()
        try:
            expected_version = int(if_match.strip('"').replace("W/", ""))
        except ValueError:
            raise PreconditionRequiredError("If-Match must be the version from the last read") from None
        if payment.version != expected_version:
            raise VersionConflictError(payment.version)

        client = await customers.get(session, org_id, payment.client_id)
        new_project = payload.work_unit_id
        if new_project != payment.work_unit_id:
            if new_project is not None:
                await payment_projects.check_project(delivery, org_id, payment.client_id, new_project)
            if not payment.history_only:
                # Posted money: not in a closed or locked month, and not once its bank line is reconciled.
                await ledger_postings.check_changeable(
                    session, org_id, sales_postings.PAYMENT, payment.id,
                    payment.received_at.date() if payment.received_at else None,
                )
                await bank_transactions.ensure_record_not_reconciled(session, org_id, "payment", payment.id)
            payment.work_unit_id = new_project
            payment.version += 1
            await session.flush()
            await sales_postings.sync_payment(session, payment, created_by=user_id)
        allocs = list(
            (
                await session.execute(
                    select(PaymentAllocation, Invoice.invoice_no)
                    .outerjoin(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                    .where(PaymentAllocation.payment_id == payment.id)
                )
            ).all()
        )
        return await _with_entries(session, payment, format_payment_response(payment, client, allocs))

    @staticmethod
    async def allocate_payment(
        session: AsyncSession,
        payment_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: AllocationBatch,
        if_match: Optional[str] = None,
    ) -> PaymentResponse:
        payment = await session.get(Payment, payment_id)
        if not payment or payment.organization_id != org_id:
            raise PaymentNotFoundError(str(payment_id))

        if if_match is None:
            raise PreconditionRequiredError()
        expected_version = int(if_match.strip('"').replace("W/", ""))
        if payment.version != expected_version:
            raise VersionConflictError(payment.version)

        client = await customers.get(session, org_id, payment.client_id)

        alloc_query = (
            select(PaymentAllocation, Invoice.invoice_no)
            .outerjoin(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .where(PaymentAllocation.payment_id == payment.id)
        )
        alloc_res = await session.execute(alloc_query)
        existing_allocs = list(alloc_res.all())

        for alloc_in in payload.allocations:
            allocated_at = (
                datetime.combine(alloc_in.allocated_on, datetime.min.time())
                if alloc_in.allocated_on
                else datetime.now(timezone.utc).replace(tzinfo=None)
            )
            existing_allocs.append(await _apply_allocation(session, org_id, payment, alloc_in, allocated_at))

        payment.version += 1
        await session.flush()
        return await _with_entries(session, payment, format_payment_response(payment, client, existing_allocs))
