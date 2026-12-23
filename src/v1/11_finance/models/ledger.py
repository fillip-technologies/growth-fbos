"""
The general ledger: the company's accounts and the balanced journal entries every money event writes.

- `ledger_accounts` is the chart of accounts. System accounts (`system_key` set) come from the
  template and are what posting rules find; people may rename them but not delete them or change
  their type.
- `journal_entries` are never edited once posted: a change is a reversal (the mirror entry) plus a
  new entry. `(organization, source_service, source_type, source_id, source_event)` is unique, so a
  retried posting finds the entry it already made.
- `journal_lines` carry amounts in the books' currency (debit or credit, never both) and the
  dimensions reports cut by (client, vendor, project, unit, offering, subscription, GSTIN).
- `accounting_periods` are months of the company's fiscal year; a closed one refuses postings.

Amounts are Numeric(14, 2), like every other money column here.
"""
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType
from models.finance import MONEY, utcnow

ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")
# Debit raises the balance of these; credit raises the others.
DEBIT_NORMAL_TYPES = ("asset", "expense")


class LedgerAccount(Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_ledger_accounts_org_code"),
        UniqueConstraint("organization_id", "system_key", name="uq_ledger_accounts_org_system_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # bank | cash | card | receivable | payable | tax | advance | prepaid | investment | fixed_asset |
    # contra_asset | deferred_income | loan | capital | retained_earnings | opening_balance | income | expense
    sub_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    parent_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=True)
    # Template accounts carry a stable key posting rules look them up by; null for accounts people add.
    system_key: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(15), nullable=True)
    tds_section: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class AccountingPeriod(Base):
    __tablename__ = "accounting_periods"
    __table_args__ = (UniqueConstraint("organization_id", "starts_on", name="uq_accounting_periods_org_start"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    fiscal_year: Mapped[str] = mapped_column(String(9), nullable=False)  # "2026-27"
    starts_on: Mapped[date] = mapped_column(Date, nullable=False)
    ends_on: Mapped[date] = mapped_column(Date, nullable=False)  # inclusive
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open")  # open | closed
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    closed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Why it was last opened again after a close, and by whom.
    reopen_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    reopened_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    reopened_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class BooksLockChange(Base):
    """One move of the books lock date: who, when, from what to what, and why."""

    __tablename__ = "books_lock_history"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    old_locked_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    new_locked_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    changed_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class JournalCounter(Base):
    """The last journal number used in a fiscal year (locked while the next is taken)."""

    __tablename__ = "journal_counters"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
    fiscal_year: Mapped[str] = mapped_column(String(9), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    __table_args__ = (
        UniqueConstraint("organization_id", "entry_no", name="uq_journal_entries_org_no"),
        UniqueConstraint(
            "organization_id", "source_service", "source_type", "source_id", "source_event",
            name="uq_journal_entries_source",
        ),
        Index("ix_journal_entries_org_date", "organization_id", "entry_date"),
        Index("ix_journal_entries_source", "organization_id", "source_type", "source_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    # Given when the entry posts: a pending or rejected one has no number.
    entry_no: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    period_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("accounting_periods.id"), nullable=False)
    # What made it: e.g. finance / expense / <expense id> / recorded; finance / manual_journal / null / <uuid>.
    source_service: Mapped[str] = mapped_column(String(30), nullable=False)
    source_type: Mapped[str] = mapped_column(String(40), nullable=False)
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    source_event: Mapped[str] = mapped_column(String(80), nullable=False)
    memo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    total: Mapped[Decimal] = mapped_column(MONEY, nullable=False)  # sum of the debits (= sum of the credits)
    # posted | reversed | pending | rejected. Only posted and reversed entries are in the books.
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="posted")
    reversal_of_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("journal_entries.id"), nullable=True)
    reversed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    approved_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    rejected_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # approved or rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class JournalLine(Base):
    __tablename__ = "journal_lines"
    __table_args__ = (Index("ix_journal_lines_account", "account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    entry_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("journal_entries.id"), nullable=False, index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    debit: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    credit: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    # The books' currency for now; a foreign-currency line keeps its own currency and rate (later phase).
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False, default=Decimal("1"))
    memo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    party_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # customer | vendor | employee
    party_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    vertical_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    offering_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    subscription_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(15), nullable=True)


DIMENSIONS = ("party_type", "party_id", "work_unit_id", "org_unit_id", "vertical_id", "offering_id", "subscription_id", "gstin")
