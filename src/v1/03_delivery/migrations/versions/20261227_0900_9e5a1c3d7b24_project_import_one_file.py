"""One-file imports: a projects import can take customers from a customer import and skip projects already there; a team
import can take projects from a projects import of the same file.

Revision ID: 9e5a1c3d7b24
Revises: 8d4f0b2e6c93
Create Date: 2026-12-27 09:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "9e5a1c3d7b24"
down_revision: Union[str, None] = "8d4f0b2e6c93"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("project_imports") as batch:
        batch.add_column(sa.Column("customer_import_id", database.types.UUIDType(length=36), nullable=True))
        batch.add_column(sa.Column("project_import_id", database.types.UUIDType(length=36), nullable=True))
        batch.add_column(sa.Column("skip_existing", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("project_imports") as batch:
        batch.drop_column("skip_existing")
        batch.drop_column("project_import_id")
        batch.drop_column("customer_import_id")
