"""billing milestones reached in a project mark the contract's payment ready to bill: the setting

Revision ID: c9d0e1f2a3b9
Revises: b8c9d0e1f2a8
Create Date: 2026-12-15 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9d0e1f2a3b9'
down_revision: Union[str, None] = 'b8c9d0e1f2a8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # A database a development build ran create_all on already has it, made from the same model.
    if 'billing_milestones' not in _columns('delivery_settings'):
        # Existing rows keep today's behaviour: off.
        op.add_column(
            'delivery_settings',
            sa.Column('billing_milestones', sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    if 'billing_milestones' in _columns('delivery_settings'):
        with op.batch_alter_table('delivery_settings') as batch:
            batch.drop_column('billing_milestones')
