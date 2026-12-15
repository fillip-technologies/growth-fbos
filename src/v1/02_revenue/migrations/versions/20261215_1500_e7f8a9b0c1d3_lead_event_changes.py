"""A lead's corrected details (sale → project plan, B5): lead_events.changes holds the old and new
value of each detail a `details_changed` event corrected.

Revision ID: e7f8a9b0c1d3
Revises: d6e7f8a9b0c2
Create Date: 2026-12-15 15:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e7f8a9b0c1d3"
down_revision: Union[str, None] = "d6e7f8a9b0c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_changes() -> bool:
    return "changes" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("lead_events")}


def upgrade() -> None:
    if _has_changes():
        return
    with op.batch_alter_table("lead_events") as batch:
        batch.add_column(sa.Column("changes", sa.JSON(), nullable=True))


def downgrade() -> None:
    if not _has_changes():
        return
    with op.batch_alter_table("lead_events") as batch:
        batch.drop_column("changes")
