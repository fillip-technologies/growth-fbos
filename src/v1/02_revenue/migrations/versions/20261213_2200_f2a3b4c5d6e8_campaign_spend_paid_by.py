"""ad_campaigns.spend_paid_by: who pays the ad platform (client | agency).

Existing campaigns run for a customer stay "client" (nothing billed back); our own campaigns
(for_whom = company) are "agency".

Revision ID: f2a3b4c5d6e8
Revises: e1f2a3b4c5d7
Create Date: 2026-12-13 22:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f2a3b4c5d6e8"
down_revision: Union[str, None] = "e1f2a3b4c5d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "ad_campaigns"
COLUMN = "spend_paid_by"


def _existing() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if COLUMN in _existing():
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column(COLUMN, sa.String(20), nullable=False, server_default="client"))
    op.execute(sa.text(f"UPDATE {TABLE} SET {COLUMN} = 'agency' WHERE for_whom = 'company'"))


def downgrade() -> None:
    if COLUMN not in _existing():
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)
