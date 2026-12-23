"""
Finance records: operating expenses and the company's investments with the income they bring.

What does NOT belong here, so the CEO Command Center never counts money twice:
- hardware bought through purchase orders (inventory / Fixly),
- costs recorded against an asset or subscription (assets),
- salaries and payroll (people),
- costs of delivering a project, including what an associate is paid (delivery cost entries).

Amounts are Numeric(14, 2). An expense's `amount` is before tax; `tax_amount` is kept beside it,
the same rule as revenue (net of tax).
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, false, true
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

MONEY = Numeric(14, 2)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FinanceSettings(Base):
    """One row per organization; without a row every setting is at its default."""

    __tablename__ = "finance_settings"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
    # An expense whose total (amount + tax) is above this waits for someone with
    # `finance.expense.approve`. NULL: expenses never wait.
    expense_approval_threshold: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    # A bill whose grand total is above this waits for someone with `finance.bill.approve` (P4-o).
    bill_approval_threshold: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    default_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    # Books locked up to this day (inclusive): nothing dated on or before it posts, changes or reverses.
    # Changed only through `services/books_lock.py`, which keeps the history.
    books_locked_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # The day the books begin. A payment or expense dated before it is `history_only`: kept for the
    # customer and project, never posted. NULL: every record is posted as before.
    # Changed only through `services/books_start.py`, which checks nothing posted lies before it.
    books_start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # A manual journal by someone without `finance.journal.approve` waits for approval (P8-b).
    journal_approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Advance billing for more than a month is income month by month, not on the invoice date (D5).
    recognise_advance_billing_monthly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The background runner posts last month's depreciation by itself.
    auto_depreciation: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The bank or cash ledger account money is paid from / received into unless a record names one.
    default_money_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Dedicated bank account for payroll disbursements; falls back to default_money_account_id (step 4.11).
    payroll_money_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # --- Billing (moved from the CRM's billing settings, Money plan phase 2). Services ask
    # `finance/policies.py`, never these columns directly.
    # An invoice for a contract that has a billing schedule must come from one of its lines,
    # so nothing is billed twice. Invoices without a contract are never affected.
    invoice_requires_schedule: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    # A credit note after the legal limit (a `deadline` entry): block = refused; warn_with_reason
    # = allowed when the request gives a reason, which is kept on the credit note.
    credit_note_deadline_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="block", server_default="block")
    # Collections chase what is genuinely owed: the balance less the TDS the customer is
    # expected to withhold. Off: the full balance.
    collections_on_net: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    # Days from issue to due date when an invoice doesn't give one.
    default_payment_terms_days: Mapped[int] = mapped_column(Integer, nullable=False, default=15, server_default="15")
    # Category for lines that name none; overrides the regime's default.
    default_tax_category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # What the organization is when customers withhold TDS from it (company, firm, individual…):
    # some sections deduct at different rates by deductee. None: the sections' default rate.
    deductee_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # Recurring engine (Money plan phase 5, P5-c / step 5.10): draft | issue
    subscription_invoice_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft", server_default="draft"
    )
    subscription_reminder_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30"
    )
    # UPI payment QR on INR invoice and statement PDFs (Money plan phase 7, step 7.3).
    upi_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    upi_payee_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # Payment reminders (Money plan step 7.8): off until the company switches them on; days are
    # counted from the due date, NULL meaning finance/reminders.DEFAULT_REMINDER_DAYS.
    invoice_reminders_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    invoice_reminder_days: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class ExpenseCategory(Base):
    __tablename__ = "expense_categories"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_expense_categories_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Switched off: kept for old expenses, not offered for new ones.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The expense account its expenses post to; built-ins point at their template account.
    ledger_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Expense(Base):
    __tablename__ = "expenses"
    __table_args__ = (
        Index("ix_expenses_org_date", "organization_id", "expense_date"),
        Index("ix_expenses_org_status", "organization_id", "approval_status"),
        UniqueConstraint("organization_id", "external_ref", name="uq_expenses_org_external_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    category_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("expense_categories.id"), nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    vendor_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    vendor_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    # intra | inter | none; NULL for older rows (keeps posting to gst_input_unclassified, P4-k).
    gst_split: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    expense_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)  # before tax
    tax_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    # unpaid | paid
    payment_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unpaid")
    paid_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    payment_reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # The bank or cash account it was paid from (the organization's default when not given).
    paid_from_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Links to other services' records (no foreign keys across services).
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # The bill or receipt, held by the documents service.
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # pending_approval | approved | rejected. Only approved expenses count in totals.
    approval_status: Mapped[str] = mapped_column(String(20), nullable=False, default="approved")
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    decision_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The control request it waits on (gap plan C4.2), and which application of the approval rule it
    # is (the request's subject version: an edit that needs approving again moves it on).
    approval_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    approval_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Dated before the books start date: counts on its project, but posts nothing and stays out of
    # the books, bank matching and summaries. Worked out on the server from `expense_date`.
    history_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The cost's number in the earlier system (set by the expense import): one expense per reference.
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class Investment(Base):
    __tablename__ = "investments"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # fixed_deposit | mutual_fund | equity | bond | property | other
    investment_type: Mapped[str] = mapped_column(String(30), nullable=False)
    institution: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)  # bank, AMC, broker
    reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)  # folio / account / deed no.
    # Equity in a company that is itself an organization in FBOS (relationship = investment).
    investee_organization_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    principal: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    maturity_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    expected_rate_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(7, 3), nullable=True)
    current_value: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    current_value_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # active | matured | closed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    # The bank or cash account the principal left (and comes back to on maturity).
    paid_from_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class IncomeEntry(Base):
    """Income outside sales: interest, returns, rent, dividends. Sales income is revenue's."""

    __tablename__ = "income_entries"
    __table_args__ = (Index("ix_income_entries_org_date", "organization_id", "received_on"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    investment_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("investments.id"), nullable=True, index=True)
    # interest | returns | capital_gain | dividend | rent | other
    income_type: Mapped[str] = mapped_column(String(30), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)  # gross
    tax_deducted: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))  # TDS
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    received_on: Mapped[date] = mapped_column(Date, nullable=False)
    # The bank or cash account it came into (the investment's, else the organization's default).
    received_in_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
