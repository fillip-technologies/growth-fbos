"""job description templates: a company's own reusable job descriptions

Revision ID: i4c5d6e7f8a1
Revises: h3b4c5d6e7f9
Create Date: 2026-12-11 15:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "i4c5d6e7f8a1"
down_revision: Union[str, None] = "h3b4c5d6e7f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
TABLE = "job_description_templates"


def upgrade() -> None:
    # People creates missing tables when it starts (`create_all`), so the table may be there already.
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", UUID, nullable=False),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("job_family", sa.String(length=100), nullable=True),
        sa.Column("job_level", sa.String(length=50), nullable=True),
        sa.Column("purpose", sa.Text(), nullable=True),
        sa.Column("responsibilities", sa.JSON(), nullable=False),
        sa.Column("requirements", sa.JSON(), nullable=False),
        sa.Column("working_conditions", sa.Text(), nullable=True),
        sa.Column("created_by", UUID, nullable=True),
        sa.Column("updated_by", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_job_description_templates_organization_id"), TABLE, ["organization_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_job_description_templates_organization_id"), table_name=TABLE)
    op.drop_table(TABLE)
