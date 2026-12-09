"""people.compensation.read off the member preset

`people.compensation.read` became a sensitive read (it shows every pay run and payslip), so the
`member` preset no longer carries it. New members never get it (permission_catalog); this takes it
off existing `member` presets, and off the grants the preset gave, unless another role the person
holds carries it too. Downgrade puts it back on the presets only; people get it again when the
preset is next applied to them.

Revision ID: d8f0b2c4e6a7
Revises: c7e9a1b3d5f6
Create Date: 2026-12-08 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd8f0b2c4e6a7'
down_revision: Union[str, None] = 'c7e9a1b3d5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CODE = 'people.compensation.read'
MEMBER_ROLES = "SELECT id FROM roles WHERE code = 'member'"


def upgrade() -> None:
    bind = op.get_bind()
    # Grants the member preset gave, where no other role the person holds carries the code.
    bind.execute(
        sa.text(
            f"""
            DELETE FROM user_permissions
            WHERE permission_code = :code
              AND source_role_id IN ({MEMBER_ROLES})
              AND NOT EXISTS (
                SELECT 1 FROM role_assignments ra
                JOIN role_permissions rp ON rp.role_id = ra.role_id
                WHERE ra.user_id = user_permissions.user_id
                  AND rp.permission_code = :code
                  AND ra.role_id NOT IN ({MEMBER_ROLES})
              )
            """
        ),
        {"code": CODE},
    )
    bind.execute(
        sa.text(f"DELETE FROM role_permissions WHERE permission_code = :code AND role_id IN ({MEMBER_ROLES})"),
        {"code": CODE},
    )


def downgrade() -> None:
    bind = op.get_bind()
    roles = bind.execute(sa.text(MEMBER_ROLES)).scalars().all()
    for role_id in roles:
        held = bind.execute(
            sa.text("SELECT 1 FROM role_permissions WHERE role_id = :role AND permission_code = :code"),
            {"role": role_id, "code": CODE},
        ).first()
        if held is None:
            bind.execute(
                sa.text("INSERT INTO role_permissions (role_id, permission_code) VALUES (:role, :code)"),
                {"role": role_id, "code": CODE},
            )
