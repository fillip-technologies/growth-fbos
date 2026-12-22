"""notification defaults

An organization's notification defaults, set on the Channels page instead of in the server's env:
the phone country code (it was DEFAULT_PHONE_COUNTRY_CODE). No row means 91.

Revision ID: d4f7b0c53e69
Revises: c3e6a9b42d58
Create Date: 2026-12-22 13:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'd4f7b0c53e69'
down_revision: Union[str, None] = 'c3e6a9b42d58'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'notification_defaults'


def upgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column('organization_id', database.types.UUIDType(length=36), primary_key=True),
        sa.Column('phone_country_code', sa.String(length=4), nullable=False, server_default='91'),
        sa.Column('updated_by', database.types.UUIDType(length=36), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table(TABLE)
