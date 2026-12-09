"""budget_project_link

Add `linked_work_unit_id` to Management `budgets` so project budgets live in
Management while Delivery `work_budgets` is retired (C7).

Revision ID: 8b4d6e0f2c53
Revises: 7a3c5e9f1b42
Create Date: 2026-12-09 09:15:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = '8b4d6e0f2c53'
down_revision: Union[str, None] = '7a3c5e9f1b42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {col['name'] for col in inspector.get_columns('budgets')}
    if 'linked_work_unit_id' not in columns:
        op.add_column('budgets', sa.Column('linked_work_unit_id', database.types.UUIDType(length=36), nullable=True))
    indexes = {idx['name'] for idx in inspector.get_indexes('budgets')}
    if 'ix_budgets_linked_work_unit_id' not in indexes:
        op.create_index('ix_budgets_linked_work_unit_id', 'budgets', ['linked_work_unit_id'], unique=False)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    indexes = {idx['name'] for idx in inspector.get_indexes('budgets')}
    if 'ix_budgets_linked_work_unit_id' in indexes:
        op.drop_index('ix_budgets_linked_work_unit_id', table_name='budgets')
    columns = {col['name'] for col in inspector.get_columns('budgets')}
    if 'linked_work_unit_id' in columns:
        op.drop_column('budgets', 'linked_work_unit_id')
