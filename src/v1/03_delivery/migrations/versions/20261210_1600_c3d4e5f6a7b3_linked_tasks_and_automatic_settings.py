"""Add tasks.link_key and delivery_settings.automatic_tasks (T5-1).

Revision ID: c3d4e5f6a7b3
Revises: b2c3d4e5f6a2
Create Date: 2026-12-10 16:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c3d4e5f6a7b3"
down_revision: Union[str, Sequence[str], None] = "b2c3d4e5f6a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.add_column(sa.Column("link_key", sa.String(length=255), nullable=True))
        batch.create_unique_constraint("uq_tasks_org_link_key", ["organization_id", "link_key"])

    with op.batch_alter_table("delivery_settings", schema=None) as batch:
        batch.add_column(sa.Column("automatic_tasks", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("delivery_settings", schema=None) as batch:
        batch.drop_column("automatic_tasks")

    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.drop_constraint("uq_tasks_org_link_key", type_="unique")
        batch.drop_column("link_key")
