"""Add org_letterheads: each organization's top and bottom letterhead images for its PDFs.

Revision ID: a7c1d2e3f4b5
Revises: f2a3b4c5d6e7
Create Date: 2026-12-13 12:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

import database.types

revision: str = "a7c1d2e3f4b5"
down_revision: Union[str, None] = "f2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
IMAGE = sa.LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql")


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "org_letterheads" in _tables():
        return
    op.create_table(
        "org_letterheads",
        sa.Column("organization_id", UUID, primary_key=True),
        sa.Column("header_image", IMAGE, nullable=True),
        sa.Column("header_mime", sa.String(20), nullable=True),
        sa.Column("footer_image", IMAGE, nullable=True),
        sa.Column("footer_mime", sa.String(20), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", UUID, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if "org_letterheads" in _tables():
        op.drop_table("org_letterheads")
