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
from models.bill import Bill, BillLine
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

            if bl.itc_claimable:
                cost = taxable
                claim_cgst += cgst
                claim_sgst += sgst
                claim_igst += igst
            else:
                cost = taxable + tax

            if cost > ZERO:
                journal_lines.append(LineSpec(acct_id, debit=cost, memo=bl.description, dimensions=dims))

            if bill.reverse_charge:
                rcm_cgst += cgst
                rcm_sgst += sgst
                rcm_igst += igst

        for amt, key in (
            (claim_cgst, "gst_input_cgst"),
            (claim_sgst, "gst_input_sgst"),
            (claim_igst, "gst_input_igst"),
        ):
            if amt > ZERO:
                journal_lines.append(LineSpec(await _key(session, org, key), debit=amt))

        if bill.reverse_charge:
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
