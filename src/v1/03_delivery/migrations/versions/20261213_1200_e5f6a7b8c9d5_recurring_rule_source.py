"""Recurring rules made from a contract's offerings (S-3).

Adds recurring_task_rules.source_type / source_id / source_key / source_label with a unique
(organization_id, source_key), and work_units.recurring_work_checked_at. Projects that exist now are
marked checked, so they are not back-filled: only projects made from a contract from now on get rules.

Revision ID: e5f6a7b8c9d5
Revises: d4e5f6a7b8c4
Create Date: 2026-12-13 12:00:00
"""

from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e5f6a7b8c9d5"
down_revision: Union[str, Sequence[str], None] = "d4e5f6a7b8c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
UNIQUE = "uq_recurring_task_rules_org_source_key"


def upgrade() -> None:
    with op.batch_alter_table("recurring_task_rules", schema=None) as batch:
        batch.add_column(sa.Column("source_type", sa.String(100), nullable=True))
        batch.add_column(sa.Column("source_id", UUID, nullable=True))
        batch.add_column(sa.Column("source_key", sa.String(255), nullable=True))
        batch.add_column(sa.Column("source_label", sa.String(255), nullable=True))
        batch.create_index("ix_recurring_task_rules_source_type", ["source_type"])
        batch.create_index("ix_recurring_task_rules_source_id", ["source_id"])
        batch.create_unique_constraint(UNIQUE, ["organization_id", "source_key"])
    with op.batch_alter_table("work_units", schema=None) as batch:
        batch.add_column(sa.Column("recurring_work_checked_at", sa.DateTime(timezone=True), nullable=True))
    work_units = sa.table("work_units", sa.column("recurring_work_checked_at", sa.DateTime(timezone=True)))
    op.execute(
        work_units.update()
        .where(work_units.c.recurring_work_checked_at.is_(None))
        .values(recurring_work_checked_at=datetime.now(timezone.utc))
    )


def downgrade() -> None:
    with op.batch_alter_table("work_units", schema=None) as batch:
        batch.drop_column("recurring_work_checked_at")
    with op.batch_alter_table("recurring_task_rules", schema=None) as batch:
        batch.drop_constraint(UNIQUE, type_="unique")
        batch.drop_index("ix_recurring_task_rules_source_id")
        batch.drop_index("ix_recurring_task_rules_source_type")
        batch.drop_column("source_label")
        batch.drop_column("source_key")
        batch.drop_column("source_id")
        batch.drop_column("source_type")
