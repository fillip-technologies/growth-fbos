"""
Payroll posting rules (Money plan step 4.11, P4-g, P4-h, P4-i).

People sends the disbursed run's totals to `POST /internal/payroll-postings`; Money holds the
accounting rules and posts two entries idempotently on `run_id`:
1. `accrued` on the last day of `(year, month)`:
   Dr Salaries (gross - reimbursements)
   Dr claim expense accounts (reimbursements by category)
   / Cr Salaries payable (net), Cr TDS payable (192), Cr PF payable, Cr PT payable
2. `paid` on `disbursed_date`:
   Dr Salaries payable (net) / Cr payroll bank account (setting, else default, else Bank accounts)
"""
import calendar
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, to_decimal
from models.ledger import JournalEntry
from services import chart_of_accounts as chart
from services import settings_service
from services.posting import POSTED, LineSpec, Source, post_entry

SOURCE_SERVICE = "people"
SOURCE_TYPE = "payroll_run"

CLAIM_ACCOUNT_KEYS = {
    "travel": "expense_travel",
    "office_supplies": "expense_office_supplies",
    "broadband": "expense_utilities",
}


class PayrollPostingRequest(BaseModel):
    run_id: uuid.UUID
    organization_id: uuid.UUID
    payroll_code: Optional[str] = None
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    disbursed_date: date
    total_gross: Decimal = Field(..., ge=0)
    reimbursements_by_category: dict[str, Decimal] = Field(default_factory=dict)
    total_bonus: Decimal = Field(Decimal("0.00"), ge=0)
    total_pf: Decimal = Field(Decimal("0.00"), ge=0)
    total_pt: Decimal = Field(Decimal("0.00"), ge=0)
    total_tds: Decimal = Field(Decimal("0.00"), ge=0)
    total_net: Decimal = Field(..., ge=0)
    workers_count: Optional[int] = None


async def _key(session: AsyncSession, org_id: uuid.UUID, key: str) -> uuid.UUID:
    return (await chart.system_account(session, org_id, key)).id


async def post_payroll_run(session: AsyncSession, body: PayrollPostingRequest) -> tuple[list[JournalEntry], bool]:
    org = body.organization_id
    source = Source(org, SOURCE_SERVICE, SOURCE_TYPE, body.run_id)
    label = body.payroll_code or f"{body.year}-{body.month:02d}"
    accrual_date = date(body.year, body.month, calendar.monthrange(body.year, body.month)[1])

    existing = (
        await session.execute(
            select(JournalEntry).where(
                JournalEntry.organization_id == org,
                JournalEntry.source_service == SOURCE_SERVICE,
                JournalEntry.source_type == SOURCE_TYPE,
                JournalEntry.source_id == body.run_id,
                JournalEntry.status == POSTED,
                JournalEntry.reversal_of_id.is_(None),
            )
            .order_by(JournalEntry.entry_date, JournalEntry.entry_no)
        )
    ).scalars().all()
    if len(existing) >= 2:
        return list(existing), False

    gross = to_decimal(body.total_gross)
    reimb_total = sum((to_decimal(v) for v in body.reimbursements_by_category.values()), ZERO)
    salaries_amt = max(ZERO, gross - reimb_total)
    net = to_decimal(body.total_net)
    pf = to_decimal(body.total_pf)
    pt = to_decimal(body.total_pt)
    tds = to_decimal(body.total_tds)

    salaries_id = await _key(session, org, "salaries")
    salary_payable_id = await _key(session, org, "salary_payable")
    pf_payable_id = await _key(session, org, "pf_payable")
    pt_payable_id = await _key(session, org, "pt_payable")
    tds_192_id = (await chart.tds_section_account(session, org, "salary")).id

    accrued_lines: list[LineSpec] = []
    if salaries_amt > ZERO:
        accrued_lines.append(LineSpec(salaries_id, debit=salaries_amt, memo=f"Payroll {label}"))
    for cat, raw_amt in sorted(body.reimbursements_by_category.items()):
        amt = to_decimal(raw_amt)
        if amt > ZERO:
            acct_key = CLAIM_ACCOUNT_KEYS.get(cat, "expense_other")
            accrued_lines.append(LineSpec(await _key(session, org, acct_key), debit=amt, memo=f"Claims ({cat}) {label}"))
    if net > ZERO:
        accrued_lines.append(LineSpec(salary_payable_id, credit=net, memo=f"Net salary {label}"))
    if tds > ZERO:
        accrued_lines.append(LineSpec(tds_192_id, credit=tds, memo=f"Salary TDS (192) {label}"))
    if pf > ZERO:
        accrued_lines.append(LineSpec(pf_payable_id, credit=pf, memo=f"PF payable {label}"))
    if pt > ZERO:
        accrued_lines.append(LineSpec(pt_payable_id, credit=pt, memo=f"PT payable {label}"))

    created_entries: list[JournalEntry] = []
    if accrued_lines:
        created_entries.append(
            await post_entry(session, source, "accrued", accrual_date, accrued_lines, memo=f"Payroll accrued: {label}")
        )

    payroll_bank_id = await settings_service.payroll_money_account_id(session, org) or await _key(session, org, "bank")
    if net > ZERO:
        paid_lines = [
            LineSpec(salary_payable_id, debit=net, memo=f"Salary paid {label}"),
            LineSpec(payroll_bank_id, credit=net, memo=f"Payroll payout {label}"),
        ]
        created_entries.append(
            await post_entry(session, source, "paid", body.disbursed_date, paid_lines, memo=f"Payroll paid: {label}")
        )

    await session.commit()
    return created_entries, True


async def get_payroll_postings(
    session: AsyncSession, run_id: uuid.UUID, organization_id: Optional[uuid.UUID] = None
) -> list[JournalEntry]:
    query = select(JournalEntry).where(
        JournalEntry.source_service == SOURCE_SERVICE,
        JournalEntry.source_type == SOURCE_TYPE,
        JournalEntry.source_id == run_id,
        JournalEntry.status == POSTED,
        JournalEntry.reversal_of_id.is_(None),
    )
    if organization_id is not None:
        query = query.where(JournalEntry.organization_id == organization_id)
    return list((await session.execute(query.order_by(JournalEntry.entry_date, JournalEntry.entry_no))).scalars().all())
