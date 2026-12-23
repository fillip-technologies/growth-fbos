"""One active portal link per customer, held by a unique key (Money plan P7R.14).

Revision ID: f0b4d8e2a6c9
Revises: e9a3c7d1f5b8
Create Date: 2026-12-22 20:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f0b4d8e2a6c9"
down_revision: Union[str, None] = "e9a3c7d1f5b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("customer_portal_links") as batch:
        batch.add_column(sa.Column("active_customer_id", sa.String(length=36), nullable=True))
    # Rows still active take their slot; if a customer already has two, the newest keeps it and
    # the older ones are revoked first (the table is new in 7.6, so normally there are none).
    op.execute(
        """
        UPDATE customer_portal_links SET revoked_at = CURRENT_TIMESTAMP
        WHERE revoked_at IS NULL AND id NOT IN (
            SELECT id FROM (
                SELECT l.id FROM customer_portal_links l
                WHERE l.revoked_at IS NULL AND NOT EXISTS (
                    SELECT 1 FROM customer_portal_links n
                    WHERE n.organization_id = l.organization_id AND n.customer_id = l.customer_id
                      AND n.revoked_at IS NULL
                      AND (n.created_at > l.created_at OR (n.created_at = l.created_at AND n.id > l.id))
                )
            ) AS newest
        )
        """
    )
    op.execute("UPDATE customer_portal_links SET active_customer_id = customer_id WHERE revoked_at IS NULL")
    with op.batch_alter_table("customer_portal_links") as batch:
        batch.create_unique_constraint("uq_customer_portal_links_active", ["organization_id", "active_customer_id"])


def downgrade() -> None:
    with op.batch_alter_table("customer_portal_links") as batch:
        batch.drop_constraint("uq_customer_portal_links_active", type_="unique")
        batch.drop_column("active_customer_id")
