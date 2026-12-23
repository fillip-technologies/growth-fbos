"""banking: money accounts, statement imports, transactions, transfers, rules, reconciliations (Money plan phase 3)

Revision ID: a3c7e1b9d2f4
Revises: e5b2c9d4a7f1
Create Date: 2026-12-21 12:50:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "a3c7e1b9d2f4"
down_revision: Union[str, None] = "e5b2c9d4a7f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "money_accounts",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("bank_name", sa.String(length=120), nullable=True),
        sa.Column("account_number_last4", sa.String(length=4), nullable=True),
        sa.Column("ifsc", sa.String(length=20), nullable=True),
        sa.Column("holder_name", sa.String(length=120), nullable=True),
        sa.Column("statement_mapping", sa.JSON(), nullable=True),
        sa.Column("opened_on", sa.Date(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["ledger_account_id"], ["ledger_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ledger_account_id", name="uq_money_accounts_ledger_account"),
    )
    op.create_index(op.f("ix_money_accounts_organization_id"), "money_accounts", ["organization_id"], unique=False)

    op.create_table(
        "bank_imports",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("money_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("mapping", sa.JSON(), nullable=True),
        sa.Column("date_format", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("rows_total", sa.Integer(), nullable=False),
        sa.Column("rows_new", sa.Integer(), nullable=False),
        sa.Column("rows_duplicate", sa.Integer(), nullable=False),
        sa.Column("rows_error", sa.Integer(), nullable=False),
        sa.Column("rows_warning", sa.Integer(), nullable=False),
        sa.Column("first_date", sa.Date(), nullable=True),
        sa.Column("last_date", sa.Date(), nullable=True),
        sa.Column("closing_balance", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("started_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("imported_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["money_account_id"], ["money_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_bank_imports_money_account_id"), "bank_imports", ["money_account_id"], unique=False)
    op.create_index(op.f("ix_bank_imports_organization_id"), "bank_imports", ["organization_id"], unique=False)
    op.create_index(op.f("ix_bank_imports_status"), "bank_imports", ["status"], unique=False)

    op.create_table(
        "bank_import_rows",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("import_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("row_no", sa.Integer(), nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("parsed", sa.JSON(), nullable=True),
        sa.Column("problems", sa.JSON(), nullable=False),
        sa.Column("duplicate_of_id", database.types.UUIDType(length=36), nullable=True),
        sa.ForeignKeyConstraint(["import_id"], ["bank_imports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("import_id", "row_no", name="uq_bank_import_rows_import_row"),
    )
    op.create_index(op.f("ix_bank_import_rows_import_id"), "bank_import_rows", ["import_id"], unique=False)

    op.create_table(
        "bank_rules",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("money_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("direction", sa.String(length=10), nullable=True),
        sa.Column("text_contains", sa.String(length=120), nullable=False),
        sa.Column("amount_min", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("amount_max", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("party_type", sa.String(length=20), nullable=True),
        sa.Column("party_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("memo", sa.String(length=500), nullable=True),
        sa.Column("apply_automatically", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("times_used", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["ledger_account_id"], ["ledger_accounts.id"]),
        sa.ForeignKeyConstraint(["money_account_id"], ["money_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bank_rules_org_priority", "bank_rules", ["organization_id", "priority"], unique=False)

    op.create_table(
        "reconciliations",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("money_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("statement_date", sa.Date(), nullable=False),
        sa.Column("statement_balance", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("books_balance", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("uncleared_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("bank_only", sa.JSON(), nullable=True),
        sa.Column("books_only", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("finished_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("undone_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("undone_at", sa.DateTime(), nullable=True),
        sa.Column("undo_reason", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["money_account_id"], ["money_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_reconciliations_org_acct_date",
        "reconciliations",
        ["organization_id", "money_account_id", "statement_date"],
        unique=False,
    )

    op.create_table(
        "bank_transactions",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("money_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("txn_date", sa.Date(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=True),
        sa.Column("direction", sa.String(length=10), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("reference", sa.String(length=120), nullable=True),
        sa.Column("balance_after", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("import_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("statement_seq", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("exclude_reason", sa.String(length=500), nullable=True),
        sa.Column("rule_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("reconciliation_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["import_id"], ["bank_imports.id"]),
        sa.ForeignKeyConstraint(["money_account_id"], ["money_accounts.id"]),
        sa.ForeignKeyConstraint(["reconciliation_id"], ["reconciliations.id"]),
        sa.ForeignKeyConstraint(["rule_id"], ["bank_rules.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("money_account_id", "fingerprint", name="uq_bank_transactions_account_fingerprint"),
    )
    op.create_index(
        "ix_bank_transactions_org_acct_date",
        "bank_transactions",
        ["organization_id", "money_account_id", "txn_date"],
        unique=False,
    )
    op.create_index("ix_bank_transactions_org_status", "bank_transactions", ["organization_id", "status"], unique=False)

    op.create_table(
        "bank_transaction_splits",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bank_transaction_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("memo", sa.String(length=500), nullable=True),
        sa.Column("party_type", sa.String(length=20), nullable=True),
        sa.Column("party_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("org_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("gstin", sa.String(length=15), nullable=True),
        sa.ForeignKeyConstraint(["bank_transaction_id"], ["bank_transactions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ledger_account_id"], ["ledger_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("bank_transaction_id", "line_no", name="uq_bank_txn_splits_txn_line"),
    )
    op.create_index(
        op.f("ix_bank_transaction_splits_bank_transaction_id"),
        "bank_transaction_splits",
        ["bank_transaction_id"],
        unique=False,
    )

    op.create_table(
        "bank_transaction_matches",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bank_transaction_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("record_type", sa.String(length=20), nullable=False),
        sa.Column("record_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["bank_transaction_id"], ["bank_transactions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("bank_transaction_id", "record_type", "record_id", name="uq_bank_txn_matches_txn_record"),
    )
    op.create_index(
        "ix_bank_txn_matches_org_record",
        "bank_transaction_matches",
        ["organization_id", "record_type", "record_id"],
        unique=False,
    )

    op.create_table(
        "money_transfers",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("from_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("to_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("transfer_date", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("reference", sa.String(length=120), nullable=True),
        sa.Column("memo", sa.String(length=500), nullable=True),
        sa.Column("source_bank_transaction_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["from_account_id"], ["ledger_accounts.id"]),
        sa.ForeignKeyConstraint(["to_account_id"], ["ledger_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_money_transfers_organization_id"), "money_transfers", ["organization_id"], unique=False)
    op.create_index("ix_money_transfers_org_date", "money_transfers", ["organization_id", "transfer_date"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_money_transfers_org_date", table_name="money_transfers")
    op.drop_index(op.f("ix_money_transfers_organization_id"), table_name="money_transfers")
    op.drop_table("money_transfers")

    op.drop_index("ix_bank_txn_matches_org_record", table_name="bank_transaction_matches")
    op.drop_table("bank_transaction_matches")

    op.drop_index(op.f("ix_bank_transaction_splits_bank_transaction_id"), table_name="bank_transaction_splits")
    op.drop_table("bank_transaction_splits")

    op.drop_index("ix_bank_transactions_org_status", table_name="bank_transactions")
    op.drop_index("ix_bank_transactions_org_acct_date", table_name="bank_transactions")
    op.drop_table("bank_transactions")

    op.drop_index("ix_reconciliations_org_acct_date", table_name="reconciliations")
    op.drop_table("reconciliations")

    op.drop_index("ix_bank_rules_org_priority", table_name="bank_rules")
    op.drop_table("bank_rules")

    op.drop_index(op.f("ix_bank_import_rows_import_id"), table_name="bank_import_rows")
    op.drop_table("bank_import_rows")

    op.drop_index(op.f("ix_bank_imports_status"), table_name="bank_imports")
    op.drop_index(op.f("ix_bank_imports_organization_id"), table_name="bank_imports")
    op.drop_index(op.f("ix_bank_imports_money_account_id"), table_name="bank_imports")
    op.drop_table("bank_imports")

    op.drop_index(op.f("ix_money_accounts_organization_id"), table_name="money_accounts")
    op.drop_table("money_accounts")
