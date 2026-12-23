"""Vendor payments, advance applications and vendor credits (Money plan step 4.8)."""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import (
    BillNotFoundError,
    PayablesAllocationError,
    ValidationFailedError,
    VendorCreditNotFoundError,
    VendorNotFoundError,
    VendorPaymentNotFoundError,
)
from finance.money import ZERO, to_decimal
from models.bill import (
    Bill,
    VendorCredit,
    VendorCreditApplication,
    VendorCreditCounter,
    VendorCreditLine,
    VendorPayment,
    VendorPaymentAllocation,
)
from models.vendor import Vendor
from schemas.common import PageResponse
from schemas.finance import LedgerEntryRef
from schemas.vendor_payment import (
    PaymentBillAllocationOut,
    VendorCreditApplicationOut,
    VendorCreditApplyRequest,
    VendorCreditCreate,
    VendorCreditLineOut,
    VendorCreditResponse,
    VendorPaymentAllocateRequest,
    VendorPaymentCreate,
    VendorPaymentResponse,
)
from services import bank_transactions, chart_of_accounts, payables_postings, periods
from services.pagination import paginate

ALLOCATABLE_STATUSES = ("open", "partially_paid")


async def _get_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> Vendor:
    v = await session.get(Vendor, vendor_id)
    if v is None or v.organization_id != org_id:
        raise VendorNotFoundError(str(vendor_id))
    return v


async def _get_bill(
    session: AsyncSession, org_id: uuid.UUID, bill_id: uuid.UUID, *, for_update: bool = False
) -> Bill:
    if for_update:
        b = await session.scalar(
            select(Bill).where(Bill.id == bill_id, Bill.organization_id == org_id).with_for_update()
        )
    else:
        b = await session.get(Bill, bill_id)
        if b is not None and b.organization_id != org_id:
            b = None
    if b is None:
        raise BillNotFoundError(str(bill_id))
    return b


async def refresh_bill_status(session: AsyncSession, bill: Bill) -> None:
    paid = Decimal(str(await session.scalar(
        select(func.coalesce(func.sum(VendorPaymentAllocation.amount), 0)).where(VendorPaymentAllocation.bill_id == bill.id)
    ) or 0))
    credited = Decimal(str(await session.scalar(
        select(func.coalesce(func.sum(VendorCreditApplication.amount), 0)).where(VendorCreditApplication.bill_id == bill.id)
    ) or 0))
    bill.paid_amount = paid
    bill.credit_applied = credited
    bill.balance_due = max(ZERO, to_decimal(bill.net_payable) - paid - credited)
    if bill.status not in ("draft", "awaiting_approval", "void", "rejected"):
        if bill.balance_due == ZERO and to_decimal(bill.net_payable) > ZERO:
            bill.status = "paid"
        elif paid + credited > ZERO:
            bill.status = "partially_paid"
        else:
            bill.status = "open"


async def _build_payment_responses(session: AsyncSession, org_id: uuid.UUID, payments: list[VendorPayment]) -> list[VendorPaymentResponse]:
    if not payments:
        return []
    pids = [p.id for p in payments]
    vids = {p.vendor_id for p in payments}
    vendors = {v.id: v.name for v in (await session.execute(select(Vendor).where(Vendor.id.in_(vids)))).scalars().all()}
    allocs = (
        await session.execute(
            select(VendorPaymentAllocation).where(VendorPaymentAllocation.payment_id.in_(pids))
        )
    ).scalars().all()
    bill_ids = {a.bill_id for a in allocs}
    bill_nos = (
        {b.id: b.bill_no for b in (await session.execute(select(Bill).where(Bill.id.in_(bill_ids)))).scalars().all()}
        if bill_ids else {}
    )
    alloc_map: dict[uuid.UUID, list[PaymentBillAllocationOut]] = {pid: [] for pid in pids}
    for a in allocs:
        alloc_map[a.payment_id].append(PaymentBillAllocationOut(
            id=a.id, bill_id=a.bill_id, bill_no=bill_nos.get(a.bill_id),
            amount=a.amount, is_advance_application=a.is_advance_application, applied_on=a.applied_on,
        ))
    entries = await payables_postings.standing_entries(session, org_id, payables_postings.VENDOR_PAYMENT, pids)
    out = []
    for p in payments:
        data = VendorPaymentResponse.model_validate(p)
        out.append(data.model_copy(update={
            "vendor_name": vendors.get(p.vendor_id),
            "allocations": alloc_map.get(p.id, []),
            "ledger_entries": [LedgerEntryRef.model_validate(e) for e in entries.get(p.id, [])],
        }))
    return out


async def list_vendor_payments(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    vendor_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[VendorPaymentResponse]:
    query = select(VendorPayment).where(VendorPayment.organization_id == org_id)
    if vendor_id is not None:
        query = query.where(VendorPayment.vendor_id == vendor_id)
    rows, meta = await paginate(session, query, VendorPayment, limit, cursor, order_by=VendorPayment.payment_date, descending=True, page=page)
    return PageResponse(data=await _build_payment_responses(session, org_id, rows), page=meta)


async def get_vendor_payment(session: AsyncSession, org_id: uuid.UUID, payment_id: uuid.UUID) -> VendorPaymentResponse:
    p = await session.get(VendorPayment, payment_id)
    if p is None or p.organization_id != org_id:
        raise VendorPaymentNotFoundError(str(payment_id))
    return (await _build_payment_responses(session, org_id, [p]))[0]


async def create_vendor_payment(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: VendorPaymentCreate,
) -> VendorPaymentResponse:
    vendor = await _get_vendor(session, org_id, payload.vendor_id)
    await periods.open_period_on(session, org_id, payload.payment_date)
    if payload.paid_from_account_id is not None:
        await chart_of_accounts.money_account(session, org_id, payload.paid_from_account_id, "paid_from_account_id")

    total = to_decimal(payload.amount)
    alloc_sum = sum((to_decimal(a.amount) for a in payload.allocations), ZERO)
    if alloc_sum > total:
        raise PayablesAllocationError("ALLOCATION_EXCEEDS_PAYMENT", "Allocations exceed the payment amount")

    seen_bills: dict[uuid.UUID, Decimal] = {}
    bills_by_id: dict[uuid.UUID, Bill] = {}
    for a in payload.allocations:
        bill = await _get_bill(session, org_id, a.bill_id, for_update=True)
        if bill.vendor_id != vendor.id:
            raise PayablesAllocationError("ALLOCATION_VENDOR_MISMATCH", "A payment can only settle bills of the same vendor")
        if bill.status not in ALLOCATABLE_STATUSES:
            raise PayablesAllocationError("BILL_NOT_PAYABLE", f"Bill {bill.bill_no} is {bill.status} and cannot be paid")
        seen_bills[bill.id] = seen_bills.get(bill.id, ZERO) + to_decimal(a.amount)
        if seen_bills[bill.id] > to_decimal(bill.balance_due):
            raise PayablesAllocationError(
                "ALLOCATION_EXCEEDS_BALANCE",
                f"Allocation exceeds balance due ({bill.balance_due}) on {bill.bill_no}",
            )
        bills_by_id[bill.id] = bill

    payment = VendorPayment(
        id=uuid.uuid4(),
        organization_id=org_id,
        vendor_id=vendor.id,
        payment_date=payload.payment_date,
        paid_from_account_id=payload.paid_from_account_id,
        amount=total,
        allocated_amount=alloc_sum,
        unallocated_amount=total - alloc_sum,
        initial_advance_amount=total - alloc_sum,
        currency=payload.currency,
        mode=payload.mode,
        reference=payload.reference,
        notes=payload.notes,
        created_by=user_id,
    )
    session.add(payment)
    await session.flush()

    for a in payload.allocations:
        session.add(VendorPaymentAllocation(
            id=uuid.uuid4(),
            payment_id=payment.id,
            bill_id=a.bill_id,
            amount=to_decimal(a.amount),
            is_advance_application=False,
            applied_on=payload.payment_date,
        ))
    await session.flush()

    for bill in bills_by_id.values():
        await refresh_bill_status(session, bill)
    await payables_postings.sync_vendor_payment(session, payment, created_by=user_id)
    await session.commit()
    return await get_vendor_payment(session, org_id, payment.id)


async def allocate_vendor_payment(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payment_id: uuid.UUID,
    payload: VendorPaymentAllocateRequest,
) -> VendorPaymentResponse:
    payment = await session.get(VendorPayment, payment_id)
    if payment is None or payment.organization_id != org_id:
        raise VendorPaymentNotFoundError(str(payment_id))
    applied_on = payload.applied_on or date.today()
    await periods.open_period_on(session, org_id, applied_on)

    add_sum = sum((to_decimal(a.amount) for a in payload.allocations), ZERO)
    if add_sum > to_decimal(payment.unallocated_amount):
        raise PayablesAllocationError(
            "ALLOCATION_EXCEEDS_ADVANCE",
            f"Allocation exceeds unallocated advance ({payment.unallocated_amount})",
        )

    bills_by_id: dict[uuid.UUID, Bill] = {}
    for a in payload.allocations:
        bill = await _get_bill(session, org_id, a.bill_id, for_update=True)
        if bill.vendor_id != payment.vendor_id:
            raise PayablesAllocationError("ALLOCATION_VENDOR_MISMATCH", "Bill belongs to a different vendor")
        if bill.status not in ALLOCATABLE_STATUSES:
            raise PayablesAllocationError("BILL_NOT_PAYABLE", f"Bill {bill.bill_no} is {bill.status}")
        if to_decimal(a.amount) > to_decimal(bill.balance_due):
            raise PayablesAllocationError("ALLOCATION_EXCEEDS_BALANCE", f"Allocation exceeds balance due on {bill.bill_no}")
        bills_by_id[bill.id] = bill
        session.add(VendorPaymentAllocation(
            id=uuid.uuid4(),
            payment_id=payment.id,
            bill_id=bill.id,
            amount=to_decimal(a.amount),
            is_advance_application=True,
            applied_on=applied_on,
        ))
    payment.allocated_amount = to_decimal(payment.allocated_amount) + add_sum
    payment.unallocated_amount = to_decimal(payment.amount) - payment.allocated_amount
    await session.flush()

    for bill in bills_by_id.values():
        await refresh_bill_status(session, bill)
    await payables_postings.sync_vendor_payment(session, payment, created_by=user_id)
    await session.commit()
    return await get_vendor_payment(session, org_id, payment.id)


async def delete_vendor_payment(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payment_id: uuid.UUID
) -> None:
    payment = await session.get(VendorPayment, payment_id)
    if payment is None or payment.organization_id != org_id:
        raise VendorPaymentNotFoundError(str(payment_id))
    await bank_transactions.ensure_record_not_reconciled(session, org_id, "vendor_payment", payment.id)
    await periods.open_period_on(session, org_id, payment.payment_date)

    allocs = (
        await session.execute(select(VendorPaymentAllocation).where(VendorPaymentAllocation.payment_id == payment.id))
    ).scalars().all()
    for a in allocs:
        if a.is_advance_application:
            await periods.open_period_on(session, org_id, a.applied_on)
    affected_bill_ids = {a.bill_id for a in allocs}

    await payables_postings.sync_vendor_payment(session, payment, remove=True, created_by=user_id)
    for a in allocs:
        await session.delete(a)
    await session.delete(payment)
    await session.flush()

    for bid in affected_bill_ids:
        bill = await session.get(Bill, bid)
        if bill is not None:
            await refresh_bill_status(session, bill)
    await session.commit()


# --------------------------------------------------------------------------- vendor credits


async def _next_credit_no(session: AsyncSession, org_id: uuid.UUID, credit_date: date) -> str:
    fiscal_year = (await periods.fiscal_year_for(org_id, credit_date)).label
    await session.execute(
        insert_ignore(VendorCreditCounter),
        [{"id": uuid.uuid4(), "organization_id": org_id, "fiscal_year": fiscal_year, "last_number": 0}],
    )
    counter = await session.scalar(
        select(VendorCreditCounter)
        .where(VendorCreditCounter.organization_id == org_id, VendorCreditCounter.fiscal_year == fiscal_year)
        .with_for_update()
    )
    counter.last_number += 1
    return f"VCN/{fiscal_year}/{counter.last_number:05d}"


async def _build_credit_responses(session: AsyncSession, org_id: uuid.UUID, credits: list[VendorCredit]) -> list[VendorCreditResponse]:
    if not credits:
        return []
    cids = [c.id for c in credits]
    vids = {c.vendor_id for c in credits}
    vendors = {v.id: v.name for v in (await session.execute(select(Vendor).where(Vendor.id.in_(vids)))).scalars().all()}
    lines = (
        await session.execute(select(VendorCreditLine).where(VendorCreditLine.vendor_credit_id.in_(cids)).order_by(VendorCreditLine.line_no))
    ).scalars().all()
    apps = (
        await session.execute(select(VendorCreditApplication).where(VendorCreditApplication.vendor_credit_id.in_(cids)))
    ).scalars().all()
    bill_ids = {a.bill_id for a in apps}
    bill_nos = (
        {b.id: b.bill_no for b in (await session.execute(select(Bill).where(Bill.id.in_(bill_ids)))).scalars().all()}
        if bill_ids else {}
    )
    lmap: dict[uuid.UUID, list[VendorCreditLineOut]] = {cid: [] for cid in cids}
    for l in lines:
        lmap[l.vendor_credit_id].append(VendorCreditLineOut.model_validate(l))
    amap: dict[uuid.UUID, list[VendorCreditApplicationOut]] = {cid: [] for cid in cids}
    for a in apps:
        amap[a.vendor_credit_id].append(VendorCreditApplicationOut(
            id=a.id, bill_id=a.bill_id, bill_no=bill_nos.get(a.bill_id), amount=a.amount, applied_on=a.applied_on
        ))
    entries = await payables_postings.standing_entries(session, org_id, payables_postings.VENDOR_CREDIT, cids)
    out = []
    for c in credits:
        data = VendorCreditResponse.model_validate(c)
        out.append(data.model_copy(update={
            "vendor_name": vendors.get(c.vendor_id),
            "lines": lmap.get(c.id, []),
            "applications": amap.get(c.id, []),
            "ledger_entries": [LedgerEntryRef.model_validate(e) for e in entries.get(c.id, [])],
        }))
    return out


async def list_vendor_credits(
    session: AsyncSession, org_id: uuid.UUID, *, vendor_id: Optional[uuid.UUID] = None,
    limit: int = 25, cursor: Optional[str] = None, page: Optional[int] = None,
) -> PageResponse[VendorCreditResponse]:
    query = select(VendorCredit).where(VendorCredit.organization_id == org_id)
    if vendor_id is not None:
        query = query.where(VendorCredit.vendor_id == vendor_id)
    rows, meta = await paginate(session, query, VendorCredit, limit, cursor, order_by=VendorCredit.credit_date, descending=True, page=page)
    return PageResponse(data=await _build_credit_responses(session, org_id, rows), page=meta)


async def get_vendor_credit(session: AsyncSession, org_id: uuid.UUID, credit_id: uuid.UUID) -> VendorCreditResponse:
    c = await session.get(VendorCredit, credit_id)
    if c is None or c.organization_id != org_id:
        raise VendorCreditNotFoundError(str(credit_id))
    return (await _build_credit_responses(session, org_id, [c]))[0]


async def create_vendor_credit(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payload: VendorCreditCreate
) -> VendorCreditResponse:
    vendor = await _get_vendor(session, org_id, payload.vendor_id)
    await periods.open_period_on(session, org_id, payload.credit_date)

    taxable = cgst = sgst = igst = ZERO
    for l in payload.lines:
        taxable += to_decimal(l.taxable_amount)
        cgst += to_decimal(l.cgst_amount)
        sgst += to_decimal(l.sgst_amount)
        igst += to_decimal(l.igst_amount)
    tax = cgst + sgst + igst
    grand = taxable + tax

    credit = VendorCredit(
        id=uuid.uuid4(),
        organization_id=org_id,
        vendor_id=vendor.id,
        credit_no=await _next_credit_no(session, org_id, payload.credit_date),
        vendor_note_no=payload.vendor_note_no,
        credit_date=payload.credit_date,
        currency=payload.currency,
        taxable_total=taxable,
        cgst_total=cgst,
        sgst_total=sgst,
        igst_total=igst,
        tax_total=tax,
        grand_total=grand,
        unapplied_amount=grand,
        status="open",
        notes=payload.notes,
        created_by=user_id,
    )
    session.add(credit)
    await session.flush()

    for idx, l in enumerate(payload.lines, start=1):
        session.add(VendorCreditLine(
            id=uuid.uuid4(),
            vendor_credit_id=credit.id,
            line_no=idx,
            ledger_account_id=l.ledger_account_id,
            description=l.description,
            taxable_amount=to_decimal(l.taxable_amount),
            cgst_amount=to_decimal(l.cgst_amount),
            sgst_amount=to_decimal(l.sgst_amount),
            igst_amount=to_decimal(l.igst_amount),
            itc_claimable=l.itc_claimable,
            work_unit_id=l.work_unit_id,
            org_unit_id=l.org_unit_id,
        ))
    await session.flush()
    await payables_postings.sync_vendor_credit(session, credit, created_by=user_id)
    await session.commit()
    return await get_vendor_credit(session, org_id, credit.id)


async def apply_vendor_credit(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, credit_id: uuid.UUID, payload: VendorCreditApplyRequest
) -> VendorCreditResponse:
    credit = await session.get(VendorCredit, credit_id)
    if credit is None or credit.organization_id != org_id:
        raise VendorCreditNotFoundError(str(credit_id))
    bill = await _get_bill(session, org_id, payload.bill_id, for_update=True)
    if bill.vendor_id != credit.vendor_id:
        raise PayablesAllocationError("ALLOCATION_VENDOR_MISMATCH", "Credit belongs to a different vendor")
    if bill.status not in ALLOCATABLE_STATUSES:
        raise PayablesAllocationError("BILL_NOT_PAYABLE", f"Bill {bill.bill_no} is {bill.status}")
    amt = to_decimal(payload.amount)
    if amt > to_decimal(credit.unapplied_amount):
        raise PayablesAllocationError("CREDIT_OVERAPPLIED", "Amount exceeds remaining vendor credit")
    if amt > to_decimal(bill.balance_due):
        raise PayablesAllocationError("ALLOCATION_EXCEEDS_BALANCE", "Amount exceeds bill balance due")

    session.add(VendorCreditApplication(
        id=uuid.uuid4(),
        vendor_credit_id=credit.id,
        bill_id=bill.id,
        amount=amt,
        applied_on=payload.applied_on or date.today(),
    ))
    credit.applied_amount = to_decimal(credit.applied_amount) + amt
    credit.unapplied_amount = to_decimal(credit.grand_total) - credit.applied_amount - to_decimal(credit.refunded_amount)
    if credit.unapplied_amount == ZERO:
        credit.status = "closed"
    await session.flush()
    await refresh_bill_status(session, bill)
    await session.commit()
    return await get_vendor_credit(session, org_id, credit.id)


async def delete_vendor_credit(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, credit_id: uuid.UUID) -> None:
    credit = await session.get(VendorCredit, credit_id)
    if credit is None or credit.organization_id != org_id:
        raise VendorCreditNotFoundError(str(credit_id))
    await periods.open_period_on(session, org_id, credit.credit_date)
    apps = (
        await session.execute(select(VendorCreditApplication).where(VendorCreditApplication.vendor_credit_id == credit.id))
    ).scalars().all()
    affected = {a.bill_id for a in apps}
    await payables_postings.sync_vendor_credit(session, credit, remove=True, created_by=user_id)
    for a in apps:
        await session.delete(a)
    await session.delete(credit)
    await session.flush()
    for bid in affected:
        bill = await session.get(Bill, bid)
        if bill is not None:
            await refresh_bill_status(session, bill)
    await session.commit()
