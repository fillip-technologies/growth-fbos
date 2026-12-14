"""Proposals written in FBOS or uploaded as the team's own file: source and the file's document.

Revision ID: b8d2e3f4a5c6
Revises: a7c1d2e3f4b5
Create Date: 2026-12-13 15:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "b8d2e3f4a5c6"
down_revision: Union[str, None] = "a7c1d2e3f4b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
COLUMNS = (
    ("source", lambda: sa.Column("source", sa.String(20), nullable=False, server_default="online")),
    ("file_document_id", lambda: sa.Column("file_document_id", UUID, nullable=True)),
    ("file_name", lambda: sa.Column("file_name", sa.String(255), nullable=True)),
    ("file_mime_type", lambda: sa.Column("file_mime_type", sa.String(100), nullable=True)),
)


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("proposals")}


def upgrade() -> None:
    existing = _columns()
    missing = [make() for name, make in COLUMNS if name not in existing]
    if not missing:
        return
    with op.batch_alter_table("proposals") as batch:
        for column in missing:
            batch.add_column(column)


def downgrade() -> None:
    existing = _columns()
    present = [name for name, _ in reversed(COLUMNS) if name in existing]
    if not present:
        return
    with op.batch_alter_table("proposals") as batch:
        for name in present:
            batch.drop_column(name)
