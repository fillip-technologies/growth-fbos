"""Billing schedule lines name invoices kept by Money (Money plan phase 2).

Revision ID: f4a5b6c7d8e0
Revises: e3f4a5b6c7d9
Create Date: 2026-12-18 15:00:00.000000+00:00

Invoices move to Money's database, so `billing_schedule_lines.invoice_id` can no longer have a
foreign key to this database's `invoices` table: the key is dropped and the column kept (it holds
Money's invoice id). Nothing else changes; Revenue's old billing tables are dropped in a later
deploy (P2-g). Downgrade puts the key back, which only works while every id is still in `invoices`.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f4a5b6c7d8e0"
down_revision: Union[str, None] = "e3f4a5b6c7d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "billing_schedule_lines"
# For SQLite, whose foreign keys have no names: the batch rebuild names them by this convention.
SQLITE_NAME = "fk_billing_schedule_lines_invoice_id_invoices"
NAMING = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}


def _invoice_key_names() -> list[str]:
    keys = sa.inspect(op.get_bind()).get_foreign_keys(TABLE)
    return [key["name"] for key in keys if key["referred_table"] == "invoices" and key["constrained_columns"] == ["invoice_id"]]


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(TABLE, naming_convention=NAMING) as batch:
            batch.drop_constraint(SQLITE_NAME, type_="foreignkey")
        return
    for name in _invoice_key_names():
        op.drop_constraint(name, TABLE, type_="foreignkey")


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(TABLE, naming_convention=NAMING) as batch:
            batch.create_foreign_key(SQLITE_NAME, "invoices", ["invoice_id"], ["id"], ondelete="SET NULL")
        return
    op.create_foreign_key(None, TABLE, "invoices", ["invoice_id"], ["id"], ondelete="SET NULL")
