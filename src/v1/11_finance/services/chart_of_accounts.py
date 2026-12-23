"""
The chart of accounts.

Every organization starts with one Indian template (Schedule III style), seeded on first use with
stable uuid5 ids, so seeding twice or from two instances at once inserts nothing new. Template
accounts are system accounts: posting rules find them by `system_key`, so they may be renamed
but not switched off or given another type. People add their own accounts, often under a template
one (a second bank account under "Bank accounts").
"""
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import (
    LedgerAccountCodeTakenError, LedgerAccountNotFoundError, MoneyAccountInUseError, SystemAccountChangeError,
    ValidationFailedError,
)
from models.finance import FinanceSettings
from models.ledger import DEBIT_NORMAL_TYPES, JournalEntry, JournalLine, LedgerAccount
from services.posting import IN_BOOKS

_TEMPLATE_NAMESPACE = uuid.UUID("7a4d2c1e-5b3f-4e8a-9c6d-11f1a2b3c0a1")


@dataclass(frozen=True)
class TemplateAccount:
    key: str
    code: str
    name: str
    account_type: str
    sub_type: str
    parent: Optional[str] = None  # key of the parent account
    description: Optional[str] = None


# Keys are what posting rules use; never rename one (the uuid5 ids are made from them).
TEMPLATE: tuple[TemplateAccount, ...] = (
    # Assets
    TemplateAccount("cash", "1000", "Cash in hand", "asset", "cash", description="Office cash and petty cash"),
    TemplateAccount("bank", "1010", "Bank accounts", "asset", "bank",
                    description="The company's bank account; add one account under it per bank account"),
    TemplateAccount("gateway", "1020", "Payment gateway balance", "asset", "gateway",
                    description="Money collected online and not yet paid out to the bank (Razorpay)"),
    TemplateAccount("receivables", "1100", "Trade receivables", "asset", "receivable", description="What customers owe"),
    TemplateAccount("gst_input_cgst", "1200", "GST input credit: CGST", "asset", "tax"),
    TemplateAccount("gst_input_sgst", "1201", "GST input credit: SGST/UTGST", "asset", "tax"),
    TemplateAccount("gst_input_igst", "1202", "GST input credit: IGST", "asset", "tax"),
    TemplateAccount("gst_input_unclassified", "1209", "GST input credit: to classify", "asset", "tax",
                    description="GST paid on expenses before it is split by head (CGST/SGST/IGST)"),
    TemplateAccount("tds_receivable", "1210", "TDS receivable", "asset", "tax",
                    description="Tax deducted at source by customers and banks, claimable against income tax"),
    TemplateAccount("gst_tds_receivable", "1211", "GST TDS receivable", "asset", "tax",
                    description="GST deducted at source by government customers, claimable in the GST cash ledger"),
    TemplateAccount("employee_advances", "1300", "Employee advances", "asset", "advance"),
    TemplateAccount("vendor_advances", "1310", "Advances to vendors", "asset", "advance"),
    TemplateAccount("prepaid_expenses", "1320", "Prepaid expenses", "asset", "prepaid"),
    TemplateAccount("investments", "1400", "Investments", "asset", "investment",
                    description="Fixed deposits, mutual funds, shares, bonds and property held as investments"),
    TemplateAccount("fixed_assets", "1500", "Fixed assets", "asset", "fixed_asset"),
    TemplateAccount("accumulated_depreciation", "1590", "Accumulated depreciation", "asset", "contra_asset",
                    parent="fixed_assets"),
    # Liabilities
    TemplateAccount("payables", "2000", "Trade payables", "liability", "payable", description="What we owe vendors"),
    TemplateAccount("expenses_payable", "2010", "Expenses payable", "liability", "payable",
                    description="Approved expenses not yet paid"),
    TemplateAccount("credit_cards", "2050", "Credit cards", "liability", "card"),
    TemplateAccount("gst_output_cgst", "2100", "GST output: CGST", "liability", "tax"),
    TemplateAccount("gst_output_sgst", "2101", "GST output: SGST/UTGST", "liability", "tax"),
    TemplateAccount("gst_output_igst", "2102", "GST output: IGST", "liability", "tax"),
    TemplateAccount("gst_output_cess", "2103", "GST output: compensation cess", "liability", "tax"),
    TemplateAccount("tax_output_other", "2109", "Other taxes collected", "liability", "tax",
                    description="Taxes charged on invoices that are not CGST, SGST, IGST or cess"),
    TemplateAccount("tds_payable", "2110", "TDS payable", "liability", "tax",
                    description="Tax we deducted from vendor and salary payments, due to the government"),
    TemplateAccount("salary_payable", "2200", "Salaries payable", "liability", "payable"),
    TemplateAccount("pf_payable", "2210", "Provident fund payable", "liability", "tax"),
    TemplateAccount("esi_payable", "2211", "ESI payable", "liability", "tax"),
    TemplateAccount("pt_payable", "2212", "Professional tax payable", "liability", "tax"),
    TemplateAccount("customer_advances", "2300", "Advances from customers", "liability", "advance"),
    TemplateAccount("deferred_income", "2310", "Income received in advance", "liability", "deferred_income"),
    TemplateAccount("loans", "2400", "Loans", "liability", "loan"),
    # Equity
    TemplateAccount("capital", "3000", "Owners' capital", "equity", "capital"),
    TemplateAccount("retained_earnings", "3100", "Retained earnings", "equity", "retained_earnings"),
    TemplateAccount("opening_balance_equity", "3900", "Opening balance adjustments", "equity", "opening_balance",
                    description="The other side of opening balances; should be moved to capital or retained earnings"),
    # Income
    TemplateAccount("service_income", "4000", "Income from services", "income", "income"),
    TemplateAccount("product_income", "4010", "Sales of goods", "income", "income"),
    TemplateAccount("interest_income", "4100", "Interest income", "income", "income"),
    TemplateAccount("dividend_income", "4110", "Dividend income", "income", "income"),
    TemplateAccount("rent_income", "4120", "Rent received", "income", "income"),
    TemplateAccount("investment_gains", "4130", "Gains on investments", "income", "income",
                    description="Returns and capital gains on investments (losses are a negative balance)"),
    TemplateAccount("other_income", "4190", "Other income", "income", "income"),
    # Expenses
    TemplateAccount("salaries", "5000", "Salaries and wages", "expense", "expense"),
    TemplateAccount("employer_contributions", "5010", "Employer PF and ESI", "expense", "expense"),
    TemplateAccount("expense_rent", "5100", "Rent and lease", "expense", "expense"),
    TemplateAccount("expense_utilities", "5110", "Utilities", "expense", "expense"),
    TemplateAccount("expense_travel", "5120", "Travel and conveyance", "expense", "expense"),
    TemplateAccount("expense_marketing", "5130", "Marketing and advertising", "expense", "expense"),
    TemplateAccount("expense_software", "5140", "Software and cloud", "expense", "expense"),
    TemplateAccount("expense_professional_fees", "5150", "Professional fees", "expense", "expense"),
    TemplateAccount("expense_office_supplies", "5160", "Office supplies", "expense", "expense"),
    TemplateAccount("expense_repairs", "5170", "Repairs and upkeep", "expense", "expense"),
    TemplateAccount("expense_insurance", "5180", "Insurance", "expense", "expense"),
    TemplateAccount("expense_bank_charges", "5190", "Bank and payment gateway charges", "expense", "expense"),
    TemplateAccount("expense_taxes_and_fees", "5200", "Taxes, duties and fees", "expense", "expense"),
    TemplateAccount("depreciation", "5300", "Depreciation", "expense", "expense"),
    TemplateAccount("bad_debts", "5400", "Bad debts written off", "expense", "expense"),
    TemplateAccount("expense_other", "5900", "Other expenses", "expense", "expense"),
    TemplateAccount("round_off", "5910", "Rounding off", "expense", "expense",
                    description="Invoice totals rounded to the rupee (rounding up is a negative balance)"),
    # Reverse-charge GST payable (Money plan phase 4, P4-f). Appended so existing keys are never renamed.
    TemplateAccount("gst_rcm_payable_cgst", "2104", "GST payable on reverse charge: CGST", "liability", "tax"),
    TemplateAccount("gst_rcm_payable_sgst", "2105", "GST payable on reverse charge: SGST/UTGST", "liability", "tax"),
    TemplateAccount("gst_rcm_payable_igst", "2106", "GST payable on reverse charge: IGST", "liability", "tax"),
    TemplateAccount("gst_payable", "2108", "GST payable", "liability", "tax",
                    description="GST due in cash after a month's input tax credit is set off"),
    TemplateAccount("gain_on_disposal", "4140", "Gain on sale of fixed assets", "income", "income"),
    TemplateAccount("loss_on_disposal", "5310", "Loss on sale of fixed assets", "expense", "expense"),
)

# Short section code (<=10 chars for ledger_accounts.tds_section) and display label for TDS sub-accounts (P4-d).
TDS_SECTION_META: dict[str, tuple[str, str]] = {
    "SALARY": ("192", "TDS payable: Salary (192)"),
    "192": ("192", "TDS payable: Salary (192)"),
    "PROFESSIONAL_FEES": ("194J", "TDS payable: Professional fees (194J)"),
    "194J": ("194J", "TDS payable: Professional fees (194J)"),
    "194J(B)": ("194J", "TDS payable: Professional fees (194J)"),
    "TECHNICAL_FEES": ("194JA", "TDS payable: Technical fees (194J(a))"),
    "194J(A)": ("194JA", "TDS payable: Technical fees (194J(a))"),
    "CONTRACTOR": ("194C", "TDS payable: Contractors (194C)"),
    "194C": ("194C", "TDS payable: Contractors (194C)"),
    "COMMISSION": ("194H", "TDS payable: Commission (194H)"),
    "194H": ("194H", "TDS payable: Commission (194H)"),
    "RENT_PLANT_MACHINERY": ("194IA", "TDS payable: Rent - plant (194I(a))"),
    "194I(A)": ("194IA", "TDS payable: Rent - plant (194I(a))"),
    "RENT_LAND_BUILDING": ("194IB", "TDS payable: Rent - building (194I(b))"),
    "194I(B)": ("194IB", "TDS payable: Rent - building (194I(b))"),
    "DIRECTOR_FEES": ("194JBA", "TDS payable: Director fees (194J(ba))"),
    "194J(BA)": ("194JBA", "TDS payable: Director fees (194J(ba))"),
}

TEMPLATE_BY_KEY = {account.key: account for account in TEMPLATE}
# Sub-types of the accounts money is paid from and received into.
MONEY_SUB_TYPES = ("bank", "cash", "card", "gateway")


def template_id(organization_id: uuid.UUID, key: str) -> uuid.UUID:
    return uuid.uuid5(_TEMPLATE_NAMESPACE, f"{organization_id}:{key}")


def category_account_key(category_code: str) -> str:
    """The template expense account a built-in expense category posts to."""
    key = f"expense_{category_code}"
    return key if key in TEMPLATE_BY_KEY else "expense_other"


async def ensure_chart(session: AsyncSession, organization_id: uuid.UUID) -> None:
    # A bulk write (the payment import) seeds once and says so here, rather than seeding once per account lookup.
    if session.info.get("chart_seeded") == organization_id:
        return
    rows = [
        {
            "id": template_id(organization_id, account.key),
            "organization_id": organization_id,
            "code": account.code,
            "name": account.name,
            "description": account.description,
            "account_type": account.account_type,
            "sub_type": account.sub_type,
            "parent_id": template_id(organization_id, account.parent) if account.parent else None,
            "system_key": account.key,
            "is_system": True,
            "is_active": True,
        }
        for account in TEMPLATE
    ]
    await session.execute(insert_ignore(LedgerAccount), rows)


async def system_account(session: AsyncSession, organization_id: uuid.UUID, key: str) -> LedgerAccount:
    """A template account by key (seeding the chart first)."""
    await ensure_chart(session, organization_id)
    account = await session.get(LedgerAccount, template_id(organization_id, key))
    if account is None:  # someone replaced the row's id: find it by key
        account = await session.scalar(
            select(LedgerAccount).where(LedgerAccount.organization_id == organization_id, LedgerAccount.system_key == key)
        )
    if account is None:
        raise LedgerAccountNotFoundError()
    return account


def normalize_tds_section(section: str) -> tuple[str, str]:
    """Return `(short_section <= 10 chars, account_name)` for a TDS section code or alias."""
    raw = (section or "").strip().upper()
    if raw in TDS_SECTION_META:
        return TDS_SECTION_META[raw]
    cleaned = re.sub(r"[^A-Z0-9]", "", raw)[:10] or "OTHER"
    return cleaned, f"TDS payable: {raw[:80] or cleaned}"


async def tds_section_account(
    session: AsyncSession, organization_id: uuid.UUID, section: str
) -> LedgerAccount:
    """Get or create the TDS payable sub-account for a section under `tds_payable` (P4-d)."""
    parent = await system_account(session, organization_id, "tds_payable")
    short, label = normalize_tds_section(section)
    acct_id = uuid.uuid5(_TEMPLATE_NAMESPACE, f"{organization_id}:tds_payable:{short}")
    code = f"2110-{short}"[:20]
    row = {
        "id": acct_id,
        "organization_id": organization_id,
        "code": code,
        "name": label[:120],
        "description": f"TDS deducted under section {short}",
        "account_type": "liability",
        "sub_type": "tax",
        "parent_id": parent.id,
        "system_key": f"tds_payable_{short.lower()}"[:40],
        "is_system": True,
        "is_active": True,
        "tds_section": short,
    }
    await session.execute(insert_ignore(LedgerAccount), [row])
    account = await session.get(LedgerAccount, acct_id)
    if account is None:
        account = await session.scalar(
            select(LedgerAccount).where(
                LedgerAccount.organization_id == organization_id,
                LedgerAccount.parent_id == parent.id,
                LedgerAccount.tds_section == short,
            )
        )
    if account is None:
        raise LedgerAccountNotFoundError()
    return account


async def get_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID) -> LedgerAccount:
    account = await session.get(LedgerAccount, account_id)
    if account is None or account.organization_id != organization_id:
        raise LedgerAccountNotFoundError()
    return account


async def money_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID, field: str) -> LedgerAccount:
    """A bank, cash, card or gateway account of this organization that is switched on (for "paid from")."""
    await ensure_chart(session, organization_id)
    account = await session.get(LedgerAccount, account_id)
    if account is None or account.organization_id != organization_id:
        raise ValidationFailedError(field, "no such account in this organization")
    if account.sub_type not in MONEY_SUB_TYPES or account.account_type not in ("asset", "liability"):
        raise ValidationFailedError(field, "must be a bank, cash, card or gateway account")
    if not account.is_active:
        raise ValidationFailedError(field, "this account is switched off")
    return account


async def expense_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID, field: str) -> LedgerAccount:
    """An expense account of this organization that is switched on (for an expense category)."""
    await ensure_chart(session, organization_id)
    account = await session.get(LedgerAccount, account_id)
    if account is None or account.organization_id != organization_id:
        raise ValidationFailedError(field, "no such account in this organization")
    if account.account_type != "expense":
        raise ValidationFailedError(field, "must be an expense account")
    if not account.is_active:
        raise ValidationFailedError(field, "this account is switched off")
    return account


async def list_accounts(session: AsyncSession, organization_id: uuid.UUID, *, active_only: bool = False) -> list[LedgerAccount]:
    await ensure_chart(session, organization_id)
    await session.commit()
    query = select(LedgerAccount).where(LedgerAccount.organization_id == organization_id)
    if active_only:
        query = query.where(LedgerAccount.is_active.is_(True))
    return list((await session.execute(query.order_by(LedgerAccount.code))).scalars().all())


def signed_balance(account_type: str, debit: Decimal, credit: Decimal) -> Decimal:
    """The balance in the account's normal direction: debit minus credit for assets and expenses."""
    return debit - credit if account_type in DEBIT_NORMAL_TYPES else credit - debit


async def account_totals(
    session: AsyncSession,
    organization_id: uuid.UUID,
    as_of=None,
    *,
    from_date=None,
    currency: Optional[str] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """Total debits and credits per account from posted lines (reversed entries and their reversals both count)."""
    query = (
        select(JournalLine.account_id, func.coalesce(func.sum(JournalLine.debit), 0), func.coalesce(func.sum(JournalLine.credit), 0))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.status.in_(IN_BOOKS),
        )
        .group_by(JournalLine.account_id)
    )
    if from_date is not None:
        query = query.where(JournalEntry.entry_date >= from_date)
    if as_of is not None:
        query = query.where(JournalEntry.entry_date <= as_of)
    if currency is not None:
        query = query.where(func.upper(JournalLine.currency) == currency.upper())
    if work_unit_id is not None:
        query = query.where(JournalLine.work_unit_id == work_unit_id)
    if org_unit_id is not None:
        query = query.where(JournalLine.org_unit_id == org_unit_id)
    rows = (await session.execute(query)).all()
    return {account_id: (Decimal(str(debit)), Decimal(str(credit))) for account_id, debit, credit in rows}


async def other_currency_totals(
    session: AsyncSession,
    organization_id: uuid.UUID,
    main_currency: str,
    *,
    from_date=None,
    as_of=None,
    account_types: Optional[tuple[str, ...]] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
) -> list[tuple[str, Decimal, Decimal]]:
    """Posted debit and credit totals per non-main currency, kept separate from books currency."""
    query = (
        select(
            func.upper(JournalLine.currency),
            func.coalesce(func.sum(JournalLine.debit), 0),
            func.coalesce(func.sum(JournalLine.credit), 0),
        )
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(
            JournalEntry.organization_id == organization_id,
            LedgerAccount.organization_id == organization_id,
            JournalEntry.status.in_(IN_BOOKS),
            func.upper(JournalLine.currency) != main_currency.upper(),
        )
        .group_by(func.upper(JournalLine.currency))
        .order_by(func.upper(JournalLine.currency))
    )
    if from_date is not None:
        query = query.where(JournalEntry.entry_date >= from_date)
    if as_of is not None:
        query = query.where(JournalEntry.entry_date <= as_of)
    if account_types:
        query = query.where(LedgerAccount.account_type.in_(account_types))
    if work_unit_id is not None:
        query = query.where(JournalLine.work_unit_id == work_unit_id)
    if org_unit_id is not None:
        query = query.where(JournalLine.org_unit_id == org_unit_id)
    rows = (await session.execute(query)).all()
    return [(str(cur), Decimal(str(debit)), Decimal(str(credit))) for cur, debit, credit in rows]


async def _check_parent(session: AsyncSession, account: LedgerAccount, parent_id: Optional[uuid.UUID]) -> None:
    if parent_id is None:
        return
    parent = await session.get(LedgerAccount, parent_id)
    if parent is None or parent.organization_id != account.organization_id:
        raise ValidationFailedError("parent_id", "no such account in this organization")
    if parent.account_type != account.account_type:
        raise ValidationFailedError("parent_id", "a sub-account must have the same type as its parent")
    seen = {account.id}
    walker: Optional[LedgerAccount] = parent
    while walker is not None:
        if walker.id in seen:
            raise ValidationFailedError("parent_id", "an account cannot be under itself")
        seen.add(walker.id)
        walker = await session.get(LedgerAccount, walker.parent_id) if walker.parent_id else None


async def create_account(session: AsyncSession, organization_id: uuid.UUID, values: dict) -> LedgerAccount:
    await ensure_chart(session, organization_id)
    taken = await session.scalar(
        select(LedgerAccount.id).where(LedgerAccount.organization_id == organization_id, LedgerAccount.code == values["code"])
    )
    if taken:
        raise LedgerAccountCodeTakenError(values["code"])
    parent_id = values.get("parent_id")
    if values.get("sub_type") is None and parent_id is not None:
        parent = await session.get(LedgerAccount, parent_id)
        values["sub_type"] = parent.sub_type if parent is not None else None
    account = LedgerAccount(id=uuid.uuid4(), organization_id=organization_id, is_system=False, is_active=True, **values)
    await _check_parent(session, account, parent_id)
    session.add(account)
    try:
        await session.commit()
    except IntegrityError as exc:  # someone took the code in the meantime
        await session.rollback()
        raise LedgerAccountCodeTakenError(values["code"]) from exc
    await session.refresh(account)
    return account


async def update_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID, changes: dict) -> LedgerAccount:
    account = await get_account(session, organization_id, account_id)
    if account.is_system:
        locked = [field for field in ("code", "account_type", "sub_type", "parent_id") if field in changes and changes[field] != getattr(account, field)]
        if locked:
            raise SystemAccountChangeError(locked[0])
        if changes.get("is_active") is False:
            raise SystemAccountChangeError("is_active")
    if changes.get("is_active") is False and account.is_active:
        default_id = await session.scalar(
            select(FinanceSettings.default_money_account_id).where(FinanceSettings.organization_id == organization_id)
        )
        if default_id is not None and account.id == default_id:
            raise MoneyAccountInUseError("This is the default account for payments; choose another default first")
    if "code" in changes and changes["code"] != account.code:
        taken = await session.scalar(
            select(LedgerAccount.id).where(LedgerAccount.organization_id == organization_id, LedgerAccount.code == changes["code"])
        )
        if taken:
            raise LedgerAccountCodeTakenError(changes["code"])
    if "account_type" in changes and changes["account_type"] != account.account_type:
        used = await session.scalar(select(JournalLine.id).where(JournalLine.account_id == account.id).limit(1))
        if used:
            raise ValidationFailedError("account_type", "an account with postings cannot change type")
    for field, value in changes.items():
        setattr(account, field, value)
    await _check_parent(session, account, account.parent_id)
    code = account.code  # read now: a rollback expires the object, and async code cannot reload it
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise LedgerAccountCodeTakenError(code) from exc
    await session.refresh(account)
    return account
