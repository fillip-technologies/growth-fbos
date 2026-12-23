"""
Posting rules for payables: bills, vendor payments, vendor advances, vendor credits and statutory
payments (Money plan phase 4, section 6).

All entries go through `services/posting.py` (`sync_source`). Nothing here commits: callers commit
the document and its journal entries in one transaction. Non-INR documents are not posted yet.
"""
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, to_decimal
from models.bill import (
    Bill,
    BillLine,
    VendorCredit,
    VendorCreditLine,
    VendorPayment,
    VendorPaymentAllocation,
)
from models.document_tax import DocumentTaxLine
from models.finance import ExpenseCategory
from models.ledger import JournalEntry
from services import chart_of_accounts as chart
from services.posting import BOOKS_CURRENCY, POSTED, Desired, LineSpec, Source, sync_source

SERVICE = "finance"
BILL = "bill"
VENDOR_PAYMENT = "vendor_payment"
VENDOR_CREDIT = "vendor_credit"
STATUTORY_PAYMENT = "statutory_payment"

POSTABLE_BILL_STATUSES = ("open", "partially_paid", "paid")


def source_of(organization_id: uuid.UUID, source_type: str, source_id: uuid.UUID) -> Source:
    return Source(organization_id, SERVICE, source_type, source_id)


async def _key(session: AsyncSession, org_id: uuid.UUID, key: str) -> uuid.UUID:
    return (await chart.system_account(session, org_id, key)).id


async def _line_account_id(session: AsyncSession, org_id: uuid.UUID, line: BillLine) -> uuid.UUID:
    if line.ledger_account_id is not None:
        return line.ledger_account_id
    if line.line_kind == "asset":
        return await _key(session, org_id, "fixed_assets")
    if line.expense_category_id is not None:
        cat = await session.get(ExpenseCategory, line.expense_category_id)
        if cat is not None:
            if cat.ledger_account_id is not None:
                return cat.ledger_account_id
            key = chart.category_account_key(cat.code) if cat.is_builtin else "expense_other"
            return await _key(session, org_id, key)
    return await _key(session, org_id, "expense_other")


def _cost_dims(work_unit_id: Optional[uuid.UUID], org_unit_id: Optional[uuid.UUID]) -> dict:
    dims: dict = {}
    if work_unit_id is not None:
        dims["work_unit_id"] = work_unit_id
    if org_unit_id is not None:
        dims["org_unit_id"] = org_unit_id
    return dims


def _vendor_dims(vendor_id: uuid.UUID) -> dict:
    return {"party_type": "vendor", "party_id": vendor_id}


async def sync_bill(session: AsyncSession, bill: Bill, *, created_by: Optional[uuid.UUID] = None) -> None:
    """Keep a bill's `recorded` entry in step with its status and lines."""
    org = bill.organization_id
    desired: dict[str, Desired] = {}

    if bill.status in POSTABLE_BILL_STATUSES and bill.currency == BOOKS_CURRENCY:
        bill_lines = (
            await session.execute(select(BillLine).where(BillLine.bill_id == bill.id).order_by(BillLine.line_no))
        ).scalars().all()
        tax_lines = (
            await session.execute(
                select(DocumentTaxLine).where(
                    DocumentTaxLine.document_type == "bill",
                    DocumentTaxLine.document_id == bill.id,
                )
            )
        ).scalars().all()

        journal_lines: list[LineSpec] = []
        claim_cgst = claim_sgst = claim_igst = ZERO
        rcm_cgst = rcm_sgst = rcm_igst = ZERO

        for bl in bill_lines:
            taxable = to_decimal(bl.taxable_amount)
            cgst = to_decimal(bl.cgst_amount)
            sgst = to_decimal(bl.sgst_amount)
            igst = to_decimal(bl.igst_amount)
            tax = cgst + sgst + igst
            acct_id = await _line_account_id(session, org, bl)
            dims = _cost_dims(bl.work_unit_id, bl.org_unit_id)
            if bl.subscription_id is not None:
                dims["subscription_id"] = bl.subscription_id

            if bl.itc_claimable:
                cost = taxable
                claim_cgst += cgst
                claim_sgst += sgst
                claim_igst += igst
            else:
                cost = taxable + tax

            if cost > ZERO:
                journal_lines.append(LineSpec(acct_id, debit=cost, memo=bl.description, dimensions=dims))

        # Derive reverse-charge payable lines from tax-line behaviour so category-driven RCM and mixed bills balance (R4.2).
        if tax_lines:
            for tl in tax_lines:
                if tl.behaviour != "reverse_charge":
                    continue
                amt = to_decimal(tl.tax_amount)
                box = (tl.return_box or tl.component_code or "").lower()
                if "cgst" in box:
                    rcm_cgst += amt
                elif "sgst" in box or "utgst" in box:
                    rcm_sgst += amt
                elif "igst" in box:
                    rcm_igst += amt
        elif bill.reverse_charge:
            for bl in bill_lines:
                rcm_cgst += to_decimal(bl.cgst_amount)
                rcm_sgst += to_decimal(bl.sgst_amount)
                rcm_igst += to_decimal(bl.igst_amount)

        for amt, key in (
            (claim_cgst, "gst_input_cgst"),
            (claim_sgst, "gst_input_sgst"),
            (claim_igst, "gst_input_igst"),
        ):
            if amt > ZERO:
                journal_lines.append(LineSpec(await _key(session, org, key), debit=amt))

        for amt, key in (
            (rcm_cgst, "gst_rcm_payable_cgst"),
            (rcm_sgst, "gst_rcm_payable_sgst"),
            (rcm_igst, "gst_rcm_payable_igst"),
        ):
            if amt > ZERO:
                journal_lines.append(LineSpec(await _key(session, org, key), credit=amt))

        net_payable = to_decimal(bill.net_payable)
        if net_payable > ZERO:
            journal_lines.append(
                LineSpec(
                    await _key(session, org, "payables"),
                    credit=net_payable,
                    memo=f"Bill {bill.bill_no}",
                    dimensions=_vendor_dims(bill.vendor_id),
                )
            )

        tds = to_decimal(bill.tds_amount)
        if tds > ZERO and bill.tds_section:
            tds_acct = await chart.tds_section_account(session, org, bill.tds_section)
            journal_lines.append(
                LineSpec(
                    tds_acct.id,
                    credit=tds,
                    memo=f"TDS {bill.tds_section} on {bill.bill_no}",
                    dimensions=_vendor_dims(bill.vendor_id),
                )
            )

        desired["recorded"] = Desired(
            bill.bill_date,
            journal_lines,
            f"Bill {bill.bill_no}" + (f" ({bill.vendor_invoice_no})" if bill.vendor_invoice_no else ""),
        )

    await sync_source(session, source_of(org, BILL, bill.id), desired, created_by=created_by)


async def sync_vendor_payment(
    session: AsyncSession,
    payment: VendorPayment,
    *,
    remove: bool = False,
    created_by: Optional[uuid.UUID] = None,
) -> None:
    """
    Post a vendor payment (`paid`: Dr payables + Dr advances / Cr bank) and each later advance
    application (`applied:<bill_id>`: Dr payables / Cr advances). Pass `remove=True` to reverse all.
    """
    org = payment.organization_id
    desired: dict[str, Desired] = {}
    if not remove and payment.currency == BOOKS_CURRENCY:
        allocs = (
            await session.execute(
                select(VendorPaymentAllocation)
                .where(VendorPaymentAllocation.payment_id == payment.id)
                .order_by(VendorPaymentAllocation.applied_on, VendorPaymentAllocation.id)
            )
        ).scalars().all()
        paid_from = payment.paid_from_account_id
        if paid_from is None:
            from services import settings_service
            paid_from = await settings_service.default_money_account_id(session, org) or await _key(session, org, "bank")

        payables_id = await _key(session, org, "payables")
        advances_id = await _key(session, org, "vendor_advances")
        vdims = _vendor_dims(payment.vendor_id)
        total = to_decimal(payment.amount)
        init_adv = to_decimal(payment.initial_advance_amount)
        init_alloc = total - init_adv

        paid_lines: list[LineSpec] = []
        if init_alloc > ZERO:
            paid_lines.append(LineSpec(payables_id, debit=init_alloc, memo=f"Vendor payment {payment.reference or ''}".strip(), dimensions=vdims))
        if init_adv > ZERO:
            paid_lines.append(LineSpec(advances_id, debit=init_adv, memo=f"Vendor advance {payment.reference or ''}".strip(), dimensions=vdims))
        paid_lines.append(LineSpec(paid_from, credit=total, memo=f"Vendor payment {payment.reference or ''}".strip()))
        desired["paid"] = Desired(payment.payment_date, paid_lines, f"Vendor payment ({payment.mode})")

        for alloc in allocs:
            if not alloc.is_advance_application:
                continue
            amt = to_decimal(alloc.amount)
            if amt > ZERO:
                desired[f"applied:{alloc.bill_id}"] = Desired(
                    alloc.applied_on,
                    [
                        LineSpec(payables_id, debit=amt, memo="Advance applied to bill", dimensions=vdims),
                        LineSpec(advances_id, credit=amt, memo="Advance applied to bill", dimensions=vdims),
                    ],
                    "Vendor advance applied to bill",
                )

    await sync_source(session, source_of(org, VENDOR_PAYMENT, payment.id), desired, created_by=created_by)


async def sync_vendor_credit(
    session: AsyncSession,
    credit: VendorCredit,
    *,
    remove: bool = False,
    created_by: Optional[uuid.UUID] = None,
) -> None:
    """Mirror of a bill: Dr payables / Cr expense, Cr GST input."""
    org = credit.organization_id
    desired: dict[str, Desired] = {}
    if not remove and credit.currency == BOOKS_CURRENCY:
        clines = (
            await session.execute(
                select(VendorCreditLine)
                .where(VendorCreditLine.vendor_credit_id == credit.id)
                .order_by(VendorCreditLine.line_no)
            )
        ).scalars().all()
        jlines: list[LineSpec] = []
        claim_cgst = claim_sgst = claim_igst = ZERO
        for cl in clines:
            taxable = to_decimal(cl.taxable_amount)
            cgst = to_decimal(cl.cgst_amount)
            sgst = to_decimal(cl.sgst_amount)
            igst = to_decimal(cl.igst_amount)
            tax = cgst + sgst + igst
            dims = _cost_dims(cl.work_unit_id, cl.org_unit_id)
            if cl.itc_claimable:
                cost = taxable
                claim_cgst += cgst
                claim_sgst += sgst
                claim_igst += igst
            else:
                cost = taxable + tax
            if cost > ZERO:
                jlines.append(LineSpec(cl.ledger_account_id, credit=cost, memo=cl.description, dimensions=dims))
        for amt, key in (
            (claim_cgst, "gst_input_cgst"),
            (claim_sgst, "gst_input_sgst"),
            (claim_igst, "gst_input_igst"),
        ):
            if amt > ZERO:
                jlines.append(LineSpec(await _key(session, org, key), credit=amt))
        grand = to_decimal(credit.grand_total)
        if grand > ZERO:
            jlines.append(
                LineSpec(
                    await _key(session, org, "payables"),
                    debit=grand,
                    memo=f"Vendor credit {credit.credit_no}",
                    dimensions=_vendor_dims(credit.vendor_id),
                )
            )
        desired["recorded"] = Desired(credit.credit_date, jlines, f"Vendor credit {credit.credit_no}")

    await sync_source(session, source_of(org, VENDOR_CREDIT, credit.id), desired, created_by=created_by)


_STATUTORY_KEYS = {
    "pf": "pf_payable",
    "esi": "esi_payable",
    "pt": "pt_payable",
    "gst": "gst_payable",
}


async def sync_statutory_payment(
    session: AsyncSession,
    payment,
    *,
    remove: bool = False,
    created_by: Optional[uuid.UUID] = None,
) -> None:
    """Dr TDS (section sub-account) / PF / ESI / PT / GST payable; Dr Taxes & fees (interest, late fee) / Cr bank."""
    org = payment.organization_id
    desired: dict[str, Desired] = {}
    if not remove:
        paid_from = payment.paid_from_account_id
        if paid_from is None:
            from services import settings_service
            paid_from = await settings_service.default_money_account_id(session, org) or await _key(session, org, "bank")
        if payment.kind == "tds":
            payable_id = (await chart.tds_section_account(session, org, payment.tds_section or "OTHER")).id
            label = f"TDS {payment.tds_section}"
        else:
            payable_id = await _key(session, org, _STATUTORY_KEYS[payment.kind])
            label = payment.kind.upper()

        amt = to_decimal(payment.amount)
        interest_fee = to_decimal(payment.interest) + to_decimal(payment.late_fee)
        total = amt + interest_fee
        lines = [LineSpec(payable_id, debit=amt, memo=f"{label} payment ({payment.period_month})")]
        if interest_fee > ZERO:
            lines.append(LineSpec(
                await _key(session, org, "expense_taxes_and_fees"),
                debit=interest_fee,
                memo=f"{label} interest/late fee ({payment.period_month})",
            ))
        lines.append(LineSpec(paid_from, credit=total, memo=f"Challan {payment.challan_no or ''}".strip()))
        desired["paid"] = Desired(payment.payment_date, lines, f"Statutory payment: {label} {payment.period_month}")

    await sync_source(session, source_of(org, STATUTORY_PAYMENT, payment.id), desired, created_by=created_by)


async def standing_entries(
    session: AsyncSession,
    organization_id: uuid.UUID,
    source_type: str,
    source_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[JournalEntry]]:
    if not source_ids:
        return {}
    rows = (
        await session.execute(
            select(JournalEntry)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.source_service == SERVICE,
                JournalEntry.source_type == source_type,
                JournalEntry.source_id.in_(source_ids),
                JournalEntry.status == POSTED,
                JournalEntry.reversal_of_id.is_(None),
            )
            .order_by(JournalEntry.entry_date, JournalEntry.entry_no)
        )
    ).scalars().all()
    grouped: dict[uuid.UUID, list[JournalEntry]] = {sid: [] for sid in source_ids}
    for entry in rows:
        grouped[entry.source_id].append(entry)
    return grouped
