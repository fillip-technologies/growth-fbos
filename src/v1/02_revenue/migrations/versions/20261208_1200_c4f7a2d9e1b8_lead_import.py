"""lead import: leads.external_ref, and the lead_imports / lead_import_rows tables

A CSV import of leads from an earlier system keeps each lead's old id in `leads.external_ref`
(unique per organization, empty on every existing lead), so the same file imported again finds
its leads instead of adding them twice. An import is checked row by row first (kept in
`lead_import_rows`), then written in one transaction (`lead_imports` records the job).

Revision ID: c4f7a2d9e1b8
Revises: b8e3f1a5c9d2
Create Date: 2026-12-08 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'c4f7a2d9e1b8'
down_revision: Union[str, None] = 'b8e3f1a5c9d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
LEADS = 'leads'
EXTERNAL_REF_UNIQUE = 'uq_leads_org_external_ref'


def _inspector() -> sa.engine.reflection.Inspector:
    return sa.inspect(op.get_bind())


def _lead_columns() -> set[str]:
    return {column['name'] for column in _inspector().get_columns(LEADS)}


def _lead_uniques() -> set[str]:
    return {constraint['name'] for constraint in _inspector().get_unique_constraints(LEADS)}


def upgrade() -> None:
    if 'external_ref' not in _lead_columns():
        with op.batch_alter_table(LEADS) as batch:
            batch.add_column(sa.Column('external_ref', sa.String(length=100), nullable=True))
    if EXTERNAL_REF_UNIQUE not in _lead_uniques():
        with op.batch_alter_table(LEADS) as batch:
            batch.create_unique_constraint(EXTERNAL_REF_UNIQUE, ['organization_id', 'external_ref'])

    tables = set(_inspector().get_table_names())
    if 'lead_imports' not in tables:
        op.create_table(
            'lead_imports',
            sa.Column('id', UUID, nullable=False),
            sa.Column('organization_id', UUID, nullable=False),
            sa.Column('file_name', sa.String(length=255), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False),
            sa.Column('total_rows', sa.Integer(), nullable=False),
            sa.Column('update_existing', sa.Boolean(), nullable=False),
            sa.Column('created', sa.Integer(), nullable=False),
            sa.Column('updated', sa.Integer(), nullable=False),
            sa.Column('skipped', sa.Integer(), nullable=False),
            sa.Column('failure', sa.Text(), nullable=True),
            sa.Column('started_by', UUID, nullable=False),
            sa.Column('started_at', sa.DateTime(), nullable=False),
            sa.Column('finished_at', sa.DateTime(), nullable=True),
            sa.Column('version', sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_lead_imports_organization_id'), 'lead_imports', ['organization_id'], unique=False)
        op.create_index(op.f('ix_lead_imports_status'), 'lead_imports', ['status'], unique=False)
    if 'lead_import_rows' not in tables:
        op.create_table(
            'lead_import_rows',
            sa.Column('id', UUID, nullable=False),
            sa.Column('import_id', UUID, nullable=False),
            sa.Column('row_no', sa.Integer(), nullable=False),
            sa.Column('external_ref', sa.String(length=100), nullable=True),
            sa.Column('data', sa.JSON(), nullable=False),
            sa.Column('errors', sa.JSON(), nullable=False),
            sa.Column('warnings', sa.JSON(), nullable=False),
            sa.Column('action', sa.String(length=10), nullable=False),
            sa.Column('outcome', sa.String(length=10), nullable=True),
            sa.Column('lead_id', UUID, nullable=True),
            sa.ForeignKeyConstraint(['import_id'], ['lead_imports.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('import_id', 'row_no', name='uq_lead_import_rows_row'),
        )
        op.create_index(op.f('ix_lead_import_rows_import_id'), 'lead_import_rows', ['import_id'], unique=False)
        op.create_index(op.f('ix_lead_import_rows_external_ref'), 'lead_import_rows', ['external_ref'], unique=False)


def downgrade() -> None:
    tables = set(_inspector().get_table_names())
    if 'lead_import_rows' in tables:
        op.drop_index(op.f('ix_lead_import_rows_external_ref'), table_name='lead_import_rows')
        op.drop_index(op.f('ix_lead_import_rows_import_id'), table_name='lead_import_rows')
        op.drop_table('lead_import_rows')
    if 'lead_imports' in tables:
        op.drop_index(op.f('ix_lead_imports_status'), table_name='lead_imports')
        op.drop_index(op.f('ix_lead_imports_organization_id'), table_name='lead_imports')
        op.drop_table('lead_imports')
    if EXTERNAL_REF_UNIQUE in _lead_uniques():
        with op.batch_alter_table(LEADS) as batch:
            batch.drop_constraint(EXTERNAL_REF_UNIQUE, type_='unique')
    if 'external_ref' in _lead_columns():
        with op.batch_alter_table(LEADS) as batch:
            batch.drop_column('external_ref')
