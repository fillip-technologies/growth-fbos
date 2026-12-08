"""proforma invoices: converted_from_id / converted_to_id and sent_at on invoices

A proforma (doc_type 'proforma') is a quotation-like bill, not a tax document. Converting one
makes a tax invoice; the two point at each other. `sent_at` is when the proforma went to the
customer. All three are empty on every existing invoice.

Revision ID: b8e3f1a5c9d2
Revises: a7d2e9c4b1f6
Create Date: 2026-12-07 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'b8e3f1a5c9d2'
down_revision: Union[str, None] = 'a7d2e9c4b1f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'invoices'
INDEX = 'ix_invoices_converted_from_id'


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _indexes() -> set[str]:
    return {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    columns = _columns()
    with op.batch_alter_table(TABLE) as batch:
        if 'converted_to_id' not in columns:
            batch.add_column(sa.Column('converted_to_id', database.types.UUIDType(length=36), nullable=True))
        if 'converted_from_id' not in columns:
            batch.add_column(sa.Column('converted_from_id', database.types.UUIDType(length=36), nullable=True))
        if 'sent_at' not in columns:
            batch.add_column(sa.Column('sent_at', sa.DateTime(), nullable=True))
    if INDEX not in _indexes():
        op.create_index(INDEX, TABLE, ['converted_from_id'], unique=False)


def downgrade() -> None:
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    columns = _columns()
    with op.batch_alter_table(TABLE) as batch:
        for column in ('sent_at', 'converted_from_id', 'converted_to_id'):
            if column in columns:
                batch.drop_column(column)
