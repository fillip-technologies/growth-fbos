"""Add identity outbox table for invitation task event delivery (T5-4).

Revision ID: b3c4d5e6f7a8
Revises: a1b2c3d4e5f0
Create Date: 2026-12-10 14:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "b3c4d5e6f7a8"
down_revision: Union[str, None] = "a1b2c3d4e5f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def upgrade() -> None:
    if "outbox" not in _tables():
        op.create_table(
            "outbox",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("event_type", sa.String(100), nullable=False),
            sa.Column("aggregate_type", sa.String(100), nullable=False),
            sa.Column("aggregate_id", UUID, nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        )
    idx = _indexes("outbox")
    for name, cols in (
        ("ix_outbox_organization_id", ["organization_id"]),
        ("ix_outbox_event_type", ["event_type"]),
        ("ix_identity_outbox_pending", ["published_at", "next_attempt_at"]),
    ):
        if name not in idx:
            op.create_index(name, "outbox", cols)


def downgrade() -> None:
    if "outbox" in _tables():
        idx = _indexes("outbox")
        for name in ("ix_identity_outbox_pending", "ix_outbox_event_type", "ix_outbox_organization_id"):
            if name in idx:
                op.drop_index(name, table_name="outbox")
        op.drop_table("outbox")
