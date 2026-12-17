"""SP1 SOP steps, audience, owner unit, acknowledgement_required and policy_links.

Revision ID: a2b3c4d5e6f7
Revises: f1a2b3c4d5e6
Create Date: 2026-12-17 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "a2b3c4d5e6f7"
down_revision: Union[str, None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _columns(table: str) -> set[str]:
    return {col["name"] for col in _insp().get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {idx["name"] for idx in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()

    if "governance_policies" in tables:
        cols = _columns("governance_policies")
        added_kind = "kind" not in cols
        added_ack_req = "acknowledgement_required" not in cols
        added_audience = "audience_unit_ids" not in cols

        with op.batch_alter_table("governance_policies") as batch:
            if added_kind:
                batch.add_column(sa.Column("kind", sa.String(20), nullable=False, server_default="policy"))
            if "owner_unit_id" not in cols:
                batch.add_column(sa.Column("owner_unit_id", UUID, nullable=True))
            if added_audience:
                batch.add_column(sa.Column("audience_unit_ids", sa.JSON(), nullable=True))
            if added_ack_req:
                batch.add_column(
                    sa.Column("acknowledgement_required", sa.Boolean(), nullable=False, server_default=sa.false())
                )

        if added_audience:
            op.execute(sa.text("UPDATE governance_policies SET audience_unit_ids = '[]' WHERE audience_unit_ids IS NULL"))
            with op.batch_alter_table("governance_policies") as batch:
                batch.alter_column("audience_unit_ids", existing_type=sa.JSON(), nullable=False)

        if added_kind and "governance_policy_versions" in tables:
            op.execute(
                sa.text(
                    """
                    UPDATE governance_policies
                    SET kind = COALESCE(
                        (
                            SELECT v.kind
                            FROM governance_policy_versions v
                            WHERE v.policy_id = governance_policies.id
                            ORDER BY v.version_no DESC
                            LIMIT 1
                        ),
                        'policy'
                    )
                    """
                )
            )
        if added_ack_req:
            op.execute(
                sa.text("UPDATE governance_policies SET acknowledgement_required = TRUE WHERE kind = 'sop'")
            )

        idx_gp = _indexes("governance_policies")
        for name, col_names in (
            ("ix_governance_policies_kind", ["kind"]),
            ("ix_governance_policies_owner_unit_id", ["owner_unit_id"]),
        ):
            if name not in idx_gp:
                op.create_index(name, "governance_policies", col_names)

    if "governance_policy_versions" in tables:
        v_cols = _columns("governance_policy_versions")
        if "steps" not in v_cols:
            with op.batch_alter_table("governance_policy_versions") as batch:
                batch.add_column(sa.Column("steps", sa.JSON(), nullable=True))

    if "policy_links" not in tables:
        op.create_table(
            "policy_links",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("policy_id", UUID, sa.ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("target_type", sa.String(50), nullable=False),
            sa.Column("target_id", UUID, nullable=False),
            sa.Column("label", sa.String(255), nullable=False),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("policy_id", "target_type", "target_id", name="uq_policy_links_target"),
        )
    idx_links = _indexes("policy_links")
    for name, col_names in (
        ("ix_policy_links_policy_id", ["policy_id"]),
        ("ix_policy_links_target_id", ["target_id"]),
    ):
        if name not in idx_links:
            op.create_index(name, "policy_links", col_names)


def downgrade() -> None:
    tables = _tables()
    if "policy_links" in tables:
        op.drop_table("policy_links")

    if "governance_policy_versions" in tables:
        v_cols = _columns("governance_policy_versions")
        if "steps" in v_cols:
            with op.batch_alter_table("governance_policy_versions") as batch:
                batch.drop_column("steps")

    if "governance_policies" in tables:
        cols = _columns("governance_policies")
        idx_gp = _indexes("governance_policies")
        with op.batch_alter_table("governance_policies") as batch:
            for idx_name in ("ix_governance_policies_owner_unit_id", "ix_governance_policies_kind"):
                if idx_name in idx_gp:
                    batch.drop_index(idx_name)
            for col in ("acknowledgement_required", "audience_unit_ids", "owner_unit_id", "kind"):
                if col in cols:
                    batch.drop_column(col)
