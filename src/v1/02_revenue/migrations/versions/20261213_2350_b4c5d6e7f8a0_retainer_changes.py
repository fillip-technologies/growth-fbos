"""Changing and ending retainers (B7): contract_payment_terms.start_date (a fee changed from a date
runs from it), and contracts.notice_given_on / end_reason ("End retainer").

Revision ID: b4c5d6e7f8a0
Revises: a3b4c5d6e7f9
Create Date: 2026-12-13 23:50:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b4c5d6e7f8a0"
down_revision: Union[str, None] = "a3b4c5d6e7f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW = {
    "contract_payment_terms": [sa.Column("start_date", sa.Date(), nullable=True)],
    "contracts": [
        sa.Column("notice_given_on", sa.Date(), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
    ],
}


def _existing(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, columns in NEW.items():
        missing = [c for c in columns if c.name not in _existing(table)]
        if not missing:
            continue
        with op.batch_alter_table(table) as batch:
            for column in missing:
                batch.add_column(column)


def downgrade() -> None:
    for table, columns in NEW.items():
        present = [c.name for c in columns if c.name in _existing(table)]
        if not present:
            continue
        with op.batch_alter_table(table) as batch:
            for name in present:
                batch.drop_column(name)
