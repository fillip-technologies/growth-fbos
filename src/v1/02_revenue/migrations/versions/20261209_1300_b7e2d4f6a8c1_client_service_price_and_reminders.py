"""client_services.price and client_services.renewal_reminded_for

What a client is charged for an outside service (next to what it costs us, so the margin shows),
and the renewal date its owner was last reminded about, so each renewal is reminded once.

Revision ID: b7e2d4f6a8c1
Revises: a2b4c6d8e0f1
Create Date: 2026-12-09 13:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7e2d4f6a8c1"
down_revision: Union[str, None] = "a2b4c6d8e0f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "client_services"
COLUMNS = (
    sa.Column("price", sa.Numeric(15, 2), nullable=True),
    sa.Column("renewal_reminded_for", sa.Date(), nullable=True),
)


def _existing() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    existing = _existing()
    for column in COLUMNS:
        if column.name not in existing:
            op.add_column(TABLE, column)


def downgrade() -> None:
    existing = _existing()
    with op.batch_alter_table(TABLE) as batch:
        for column in COLUMNS:
            if column.name in existing:
                batch.drop_column(column.name)
