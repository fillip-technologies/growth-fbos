"""ledger core: chart of accounts, accounting periods, journal entries and lines (Money plan phase 1)

Also links the existing records to the ledger: an expense category's expense account, the bank or
cash account an expense or investment was paid from and income came into, and the organization's
default one. All new columns are nullable, so existing rows need nothing.

Revision ID: c4e8a1d2f3b7
Revises: b7d3f9a5c2e1
Create Date: 2026-12-18 12:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "c4e8a1d2f3b7"
down_revision: Union[str, None] = "b7d3f9a5c2e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MONEY = sa.Numeric(14, 2)

# (table, column) added to tables that exist already.
LINK_COLUMNS = (
    ("finance_settings", "default_money_account_id"),
    ("expense_categories", "ledger_account_id"),
    ("expenses", "paid_from_account_id"),
    ("investments", "paid_from_account_id"),
    ("income_entries", "received_in_account_id"),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    present = _tables()
    if "ledger_accounts" not in present:
        op.create_table(
            "ledger_accounts",
            sa.Column("id", UUIDType(), primary_key=True),
            sa.Column("organization_id", UUIDType(), nullable=False),
            sa.Column("code", sa.String(20), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("description", sa.String(500), nullable=True),
            sa.Column("account_type", sa.String(20), nullable=False),
            sa.Column("sub_type", sa.String(30), nullable=True),
            sa.Column("parent_id", UUIDType(), sa.ForeignKey("ledger_accounts.id"), nullable=True),
            sa.Column("system_key", sa.String(40), nullable=True),
            sa.Column("is_system", sa.Boolean(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("gstin", sa.String(15), nullable=True),
            sa.Column("tds_section", sa.String(10), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("organization_id", "code", name="uq_ledger_accounts_org_code"),
            sa.UniqueConstraint("organization_id", "system_key", name="uq_ledger_accounts_org_system_key"),
        )
        op.create_index("ix_ledger_accounts_organization_id", "ledger_accounts", ["organization_id"])

    if "accounting_periods" not in present:
        op.create_table(
            "accounting_periods",
            sa.Column("id", UUIDType(), primary_key=True),
            sa.Column("organization_id", UUIDType(), nullable=False),
            sa.Column("fiscal_year", sa.String(9), nullable=False),
            sa.Column("starts_on", sa.Date(), nullable=False),
            sa.Column("ends_on", sa.Date(), nullable=False),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("closed_at", sa.DateTime(), nullable=True),
            sa.Column("closed_by", UUIDType(), nullable=True),
            sa.Column("reopen_reason", sa.String(500), nullable=True),
            sa.Column("reopened_at", sa.DateTime(), nullable=True),
            sa.Column("reopened_by", UUIDType(), nullable=True),
            sa.UniqueConstraint("organization_id", "starts_on", name="uq_accounting_periods_org_start"),
        )
        op.create_index("ix_accounting_periods_organization_id", "accounting_periods", ["organization_id"])

    if "journal_counters" not in present:
        op.create_table(
            "journal_counters",
            sa.Column("organization_id", UUIDType(), primary_key=True),
            sa.Column("fiscal_year", sa.String(9), primary_key=True),
            sa.Column("last_number", sa.Integer(), nullable=False),
        )

    if "journal_entries" not in present:
        op.create_table(
            "journal_entries",
            sa.Column("id", UUIDType(), primary_key=True),
            sa.Column("organization_id", UUIDType(), nullable=False),
            sa.Column("entry_no", sa.String(30), nullable=False),
            sa.Column("entry_date", sa.Date(), nullable=False),
            sa.Column("period_id", UUIDType(), sa.ForeignKey("accounting_periods.id"), nullable=False),
            sa.Column("source_service", sa.String(30), nullable=False),
            sa.Column("source_type", sa.String(40), nullable=False),
            sa.Column("source_id", UUIDType(), nullable=True),
            sa.Column("source_event", sa.String(80), nullable=False),
            sa.Column("memo", sa.String(500), nullable=True),
            sa.Column("currency", sa.String(3), nullable=False),
            sa.Column("total", MONEY, nullable=False),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("reversal_of_id", UUIDType(), sa.ForeignKey("journal_entries.id"), nullable=True),
            sa.Column("reversed_by_id", UUIDType(), nullable=True),
            sa.Column("created_by", UUIDType(), nullable=True),
            sa.Column("approved_by", UUIDType(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("organization_id", "entry_no", name="uq_journal_entries_org_no"),
            sa.UniqueConstraint(
                "organization_id", "source_service", "source_type", "source_id", "source_event",
                name="uq_journal_entries_source",
            ),
        )
        op.create_index("ix_journal_entries_org_date", "journal_entries", ["organization_id", "entry_date"])
        op.create_index("ix_journal_entries_source", "journal_entries", ["organization_id", "source_type", "source_id"])

    if "journal_lines" not in present:
        op.create_table(
            "journal_lines",
            sa.Column("id", UUIDType(), primary_key=True),
            sa.Column("entry_id", UUIDType(), sa.ForeignKey("journal_entries.id"), nullable=False),
            sa.Column("line_no", sa.Integer(), nullable=False),
            sa.Column("account_id", UUIDType(), sa.ForeignKey("ledger_accounts.id"), nullable=False),
            sa.Column("debit", MONEY, nullable=False),
            sa.Column("credit", MONEY, nullable=False),
            sa.Column("currency", sa.String(3), nullable=False),
            sa.Column("fx_rate", sa.Numeric(18, 8), nullable=False),
            sa.Column("memo", sa.String(500), nullable=True),
            sa.Column("party_type", sa.String(20), nullable=True),
            sa.Column("party_id", UUIDType(), nullable=True),
            sa.Column("work_unit_id", UUIDType(), nullable=True),
            sa.Column("org_unit_id", UUIDType(), nullable=True),
            sa.Column("vertical_id", UUIDType(), nullable=True),
            sa.Column("offering_id", UUIDType(), nullable=True),
            sa.Column("subscription_id", UUIDType(), nullable=True),
            sa.Column("gstin", sa.String(15), nullable=True),
        )
        op.create_index("ix_journal_lines_entry_id", "journal_lines", ["entry_id"])
        op.create_index("ix_journal_lines_account", "journal_lines", ["account_id"])

    for table, column in LINK_COLUMNS:
        if column not in _columns(table):
            op.add_column(table, sa.Column(column, UUIDType(), nullable=True))


def downgrade() -> None:
    for table, column in LINK_COLUMNS:
        if column in _columns(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column)
    present = _tables()
    for table in ("journal_lines", "journal_entries", "journal_counters", "accounting_periods", "ledger_accounts"):
        if table in present:
            op.drop_table(table)
