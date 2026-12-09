"""approval engine columns

C4.0: a step keeps its approver rule and, for a pool, the permission that may decide; a request
records whether its owning service raised it; a decision keeps its idempotency key.

Revision ID: 6a1d9aab036c
Revises: f16aec0f306b
Create Date: 2026-12-08 16:03:51.497204+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '6a1d9aab036c'
down_revision: Union[str, None] = 'f16aec0f306b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {i['name'] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    if 'idempotency_key' not in _columns('approval_decisions'):
        op.add_column('approval_decisions', sa.Column('idempotency_key', sa.String(length=255), nullable=True))
    if 'uq_approval_decisions_request_key' not in _indexes('approval_decisions'):
        op.create_index(
            'uq_approval_decisions_request_key', 'approval_decisions', ['request_id', 'idempotency_key'], unique=True
        )
    if 'raised_via' not in _columns('approval_requests'):
        op.add_column('approval_requests', sa.Column('raised_via', sa.String(length=20), server_default='api', nullable=False))
    steps = _columns('approval_steps')
    if 'approver_rule' not in steps:
        op.add_column('approval_steps', sa.Column('approver_rule', sa.JSON(), nullable=True))
    if 'pool_permission' not in steps:
        op.add_column('approval_steps', sa.Column('pool_permission', sa.String(length=200), nullable=True))
    if 'ix_approval_steps_pool_permission' not in _indexes('approval_steps'):
        op.create_index(op.f('ix_approval_steps_pool_permission'), 'approval_steps', ['pool_permission'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_approval_steps_pool_permission'), table_name='approval_steps')
    with op.batch_alter_table('approval_steps') as batch:
        batch.drop_column('pool_permission')
        batch.drop_column('approver_rule')
    with op.batch_alter_table('approval_requests') as batch:
        batch.drop_column('raised_via')
    op.drop_index('uq_approval_decisions_request_key', table_name='approval_decisions')
    with op.batch_alter_table('approval_decisions') as batch:
        batch.drop_column('idempotency_key')
