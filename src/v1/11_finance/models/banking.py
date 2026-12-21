"""
Banking: money account details, statement imports, statement lines, splits, matches, transfers,
categorization rules and bank reconciliations (Money plan phase 3).

A money account extends a `ledger_accounts` row (1:1 via `ledger_account_id`, unique) with bank
details and the saved statement column mapping. Only the last 4 digits of an account number are
ever stored.

Statement lines (`bank_transactions`) carry no journal entry of their own: they are explained by
categorizing (which posts), matching to an existing record (no new entry), transferring between
own money accounts, or excluding with a reason.

`bank_transaction_matches.record_id` is polymorphic (payment, expense, income, investment,
transfer, journal_entry) and therefore carries no database foreign key.
"""
from datetime import date, datetime
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, false, true
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType
from models.finance import MONEY, utcnow

MONEY_ACCOUNT_KINDS = ("bank", "cash", "card", "gateway")
BANK_IMPORT_STATUSES = ("checking", "checked", "imported", "failed")
BANK_TXN_DIRECTIONS = ("in", "out")
BANK_TXN_STATUSES = ("unreviewed", "categorized", "matched", "transfer", "excluded")
BANK_MATCH_RECORD_TYPES = ("payment", "expense", "income", "investment", "transfer", "journal_entry")
RECONCILIATION_STATUSES = ("in_progress", "finished", "undone")


class MoneyAccount(Base):
    """Details and saved import mapping for a bank, cash, card or payment gateway ledger account."""

    __tablename__ = "money_accounts"
    __table_args__ = (
        UniqueConstraint("ledger_account_id", name="uq_money_accounts_ledger_account"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    # bank | cash | card | gateway
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    bank_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # Only the last 4 digits; full account numbers are never stored.
    account_number_last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    ifsc: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    holder_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    statement_mapping: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    opened_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class BankImport(Base):
    """One statement import job: rows are checked first, then written in one transaction."""

    __tablename__ = "bank_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    money_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("money_accounts.id"), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mapping: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    date_format: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # checking | checked | imported
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking", index=True)
    rows_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_new: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_error: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_warning: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    closing_balance: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    imported_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class BankImportRow(Base):
    """One checked row of a statement import."""

    __tablename__ = "bank_import_rows"
    __table_args__ = (
        UniqueConstraint("import_id", "row_no", name="uq_bank_import_rows_import_row"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("bank_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # Raw string values sent from the browser, keyed by mapped field name.
    values: Mapped[dict] = mapped_column(JSON, nullable=False)
    parsed: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    problems: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    duplicate_of_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class BankRule(Base):
    """Rule for suggesting or automatically applying a category to imported statement lines."""

    __tablename__ = "bank_rules"
    __table_args__ = (
        Index("ix_bank_rules_org_priority", "organization_id", "priority"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    money_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("money_accounts.id"), nullable=True)
    # in | out | NULL (both directions)
    direction: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    text_contains: Mapped[str] = mapped_column(String(120), nullable=False)
    amount_min: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    amount_max: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    party_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    party_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    memo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    apply_automatically: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    times_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class Reconciliation(Base):
    """Bank reconciliation statement for one account up to a statement date."""

    __tablename__ = "reconciliations"
    __table_args__ = (
        Index("ix_reconciliations_org_acct_date", "organization_id", "money_account_id", "statement_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    money_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("money_accounts.id"), nullable=False)
    statement_date: Mapped[date] = mapped_column(Date, nullable=False)
    statement_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    books_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    uncleared_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    bank_only: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    books_only: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # in_progress | finished | undone
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="in_progress")
    finished_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    undone_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    undone_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    undo_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class BankTransaction(Base):
    """One imported statement line on a money account."""

    __tablename__ = "bank_transactions"
    __table_args__ = (
        UniqueConstraint("money_account_id", "fingerprint", name="uq_bank_transactions_account_fingerprint"),
        Index("ix_bank_transactions_org_acct_date", "organization_id", "money_account_id", "txn_date"),
        Index("ix_bank_transactions_org_status", "organization_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    money_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("money_accounts.id"), nullable=False)
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    value_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # in | out
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    balance_after: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    import_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("bank_imports.id"), nullable=True)
    # Position of the line oldest-first within its import (handles newest-first statements).
    statement_seq: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # unreviewed | categorized | matched | transfer | excluded
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="unreviewed")
    exclude_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    rule_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("bank_rules.id"), nullable=True)
    reconciliation_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("reconciliations.id"), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class BankTransactionSplit(Base):
    """One category line of a categorized statement line (sums to the line amount)."""

    __tablename__ = "bank_transaction_splits"
    __table_args__ = (
        UniqueConstraint("bank_transaction_id", "line_no", name="uq_bank_txn_splits_txn_line"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    bank_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("bank_transactions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    memo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # Dimensions matching journal_lines.
    party_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    party_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(15), nullable=True)


class BankTransactionMatch(Base):
    """Link from a statement line to a record that already posted (no new journal entry)."""

    __tablename__ = "bank_transaction_matches"
    __table_args__ = (
        UniqueConstraint("bank_transaction_id", "record_type", "record_id", name="uq_bank_txn_matches_txn_record"),
        Index("ix_bank_txn_matches_org_record", "organization_id", "record_type", "record_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    bank_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("bank_transactions.id", ondelete="CASCADE"), nullable=False
    )
    # payment | expense | income | investment | transfer | journal_entry | vendor_payment | statutory_payment
    record_type: Mapped[str] = mapped_column(String(20), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class MoneyTransfer(Base):
    """A transfer between two of the company's own money ledger accounts."""

    __tablename__ = "money_transfers"
    __table_args__ = (
        Index("ix_money_transfers_org_date", "organization_id", "transfer_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    from_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    to_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    transfer_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    memo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # Statement line that created this transfer (null when made on the Transfers screen).
    source_bank_transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
