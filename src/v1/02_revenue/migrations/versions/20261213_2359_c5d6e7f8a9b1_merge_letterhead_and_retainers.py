"""Joins the two revenue migration lines that grew side by side from f2a3b4c5d6e7: letterheads and
proposal files (a7c1d2e3f4b5 → b8d2e3f4a5c6) and retainers (a7b8c9d0e1f2 → b4c5d6e7f8a0). No
schema change.

Revision ID: c5d6e7f8a9b1
Revises: b8d2e3f4a5c6, b4c5d6e7f8a0
Create Date: 2026-12-13 23:59:00.000000+00:00
"""

from typing import Sequence, Union

revision: str = "c5d6e7f8a9b1"
down_revision: Union[str, Sequence[str], None] = ("b8d2e3f4a5c6", "b4c5d6e7f8a0")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
