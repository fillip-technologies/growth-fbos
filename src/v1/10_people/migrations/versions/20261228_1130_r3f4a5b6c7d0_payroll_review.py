"""payroll review tables, run lifecycle fields, leave paid flag, bonus link and payslip breakdown

Revision ID: r3f4a5b6c7d0
Revises: q2e3f4a5b6c9
Create Date: 2026-12-28 11:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "r3f4a5b6c7d0"
down_revision: Union[str, None] = "q2e3f4a5b6c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def upgrade() -> None:
    # The service creates missing tables when it starts, so skip tables/columns already present.
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "payroll_policies" not in existing_tables:
        op.create_table(
            "payroll_policies",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("late_method", sa.String(length=16), nullable=False, server_default="none"),
            sa.Column("free_lates_per_month", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("lates_per_deduction", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("deduction_day_fraction", sa.Numeric(precision=4, scale=2), nullable=False, server_default="0.50"),
            sa.Column("fixed_amount_per_late", sa.Numeric(precision=14, scale=2), nullable=False, server_default="0.00"),
            sa.Column("half_day_cut", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("updated_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", name="uq_payroll_policies_org"),
        )
        op.create_index(op.f("ix_payroll_policies_organization_id"), "payroll_policies", ["organization_id"], unique=False)

    if "late_permissions" not in existing_tables:
        op.create_table(
            "late_permissions",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("scope", sa.String(length=16), nullable=False),
            sa.Column("unit_id", UUID, nullable=True),
            sa.Column("worker_id", UUID, nullable=True),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "unit_id", "worker_id", "start_date", "end_date"):
            op.create_index(op.f(f"ix_late_permissions_{column}"), "late_permissions", [column], unique=False)

    if "payroll_day_decisions" not in existing_tables:
        op.create_table(
            "payroll_day_decisions",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("work_date", sa.Date(), nullable=False),
            sa.Column("late_decision", sa.String(length=16), nullable=True),
            sa.Column("leave_paid", sa.Boolean(), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("decided_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "organization_id",
                "worker_id",
                "work_date",
                name="uq_payroll_day_decisions_org_worker_date",
            ),
        )
        for column in ("organization_id", "worker_id", "work_date"):
            op.create_index(op.f(f"ix_payroll_day_decisions_{column}"), "payroll_day_decisions", [column], unique=False)

    if "payslip_adjustments" not in existing_tables:
        op.create_table(
            "payslip_adjustments",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("payroll_run_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("label", sa.String(length=128), nullable=False),
            sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.CheckConstraint("amount > 0", name="ck_payslip_adjustments_amount_positive"),
            sa.ForeignKeyConstraint(["payroll_run_id"], ["payroll_runs.id"]),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "payroll_run_id", "worker_id"):
            op.create_index(op.f(f"ix_payslip_adjustments_{column}"), "payslip_adjustments", [column], unique=False)

    if "leave_plans" in existing_tables:
        plan_cols = {c["name"] for c in inspector.get_columns("leave_plans")}
        if "is_paid" not in plan_cols:
            op.add_column(
                "leave_plans",
                sa.Column("is_paid", sa.Boolean(), nullable=False, server_default="0"),
            )

    if "bonus_disbursements" in existing_tables:
        bonus_cols = {c["name"] for c in inspector.get_columns("bonus_disbursements")}
        if "payroll_run_id" not in bonus_cols:
            with op.batch_alter_table("bonus_disbursements") as batch_op:
                batch_op.add_column(sa.Column("payroll_run_id", UUID, nullable=True))
                batch_op.create_foreign_key(
                    "fk_bonus_disbursements_payroll_run_id",
                    "payroll_runs",
                    ["payroll_run_id"],
                    ["id"],
                )
                batch_op.create_index(
                    op.f("ix_bonus_disbursements_payroll_run_id"),
                    ["payroll_run_id"],
                    unique=False,
                )

    if "payroll_runs" in existing_tables:
        run_cols = {c["name"] for c in inspector.get_columns("payroll_runs")}
        with op.batch_alter_table("payroll_runs") as batch_op:
            if "calculated_at" not in run_cols:
                batch_op.add_column(sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=True))
            if "source_signature" not in run_cols:
                batch_op.add_column(sa.Column("source_signature", sa.String(length=64), nullable=True))
            if "approved_by" not in run_cols:
                batch_op.add_column(sa.Column("approved_by", UUID, nullable=True))
            if "approved_at" not in run_cols:
                batch_op.add_column(sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))

    if "payslips" in existing_tables:
        slip_cols = {c["name"] for c in inspector.get_columns("payslips")}
        new_slip_cols = [
            ("late_count", sa.Column("late_count", sa.Integer(), nullable=False, server_default="0")),
            ("late_allowed_count", sa.Column("late_allowed_count", sa.Integer(), nullable=False, server_default="0")),
            ("half_days", sa.Column("half_days", sa.Numeric(precision=5, scale=2), nullable=False, server_default="0")),
            (
                "unpaid_leave_days",
                sa.Column("unpaid_leave_days", sa.Numeric(precision=5, scale=2), nullable=False, server_default="0"),
            ),
            (
                "attendance_cut",
                sa.Column("attendance_cut", sa.Numeric(precision=14, scale=2), nullable=False, server_default="0"),
            ),
            (
                "late_deduction",
                sa.Column("late_deduction", sa.Numeric(precision=14, scale=2), nullable=False, server_default="0"),
            ),
            (
                "adjustment_earnings",
                sa.Column("adjustment_earnings", sa.Numeric(precision=14, scale=2), nullable=False, server_default="0"),
            ),
            (
                "adjustment_deductions",
                sa.Column("adjustment_deductions", sa.Numeric(precision=14, scale=2), nullable=False, server_default="0"),
            ),
            ("day_lines", sa.Column("day_lines", sa.JSON(), nullable=True)),
        ]
        to_add = [col for name, col in new_slip_cols if name not in slip_cols]
        if to_add:
            with op.batch_alter_table("payslips") as batch_op:
                for col in to_add:
                    batch_op.add_column(col)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "payslips" in existing_tables:
        slip_cols = {c["name"] for c in inspector.get_columns("payslips")}
        to_drop = [
            col
            for col in (
                "day_lines",
                "adjustment_deductions",
                "adjustment_earnings",
                "late_deduction",
                "attendance_cut",
                "unpaid_leave_days",
                "half_days",
                "late_allowed_count",
                "late_count",
            )
            if col in slip_cols
        ]
        if to_drop:
            with op.batch_alter_table("payslips") as batch_op:
                for col in to_drop:
                    batch_op.drop_column(col)

    if "payroll_runs" in existing_tables:
        run_cols = {c["name"] for c in inspector.get_columns("payroll_runs")}
        to_drop = [col for col in ("approved_at", "approved_by", "source_signature", "calculated_at") if col in run_cols]
        if to_drop:
            with op.batch_alter_table("payroll_runs") as batch_op:
                for col in to_drop:
                    batch_op.drop_column(col)

    if "bonus_disbursements" in existing_tables:
        bonus_cols = {c["name"] for c in inspector.get_columns("bonus_disbursements")}
        if "payroll_run_id" in bonus_cols:
            bonus_fks = {fk["name"] for fk in inspector.get_foreign_keys("bonus_disbursements") if fk.get("name")}
            bonus_idx = {idx["name"] for idx in inspector.get_indexes("bonus_disbursements") if idx.get("name")}
            with op.batch_alter_table("bonus_disbursements") as batch_op:
                # The foreign key goes first: MariaDB keeps an index a foreign key still needs.
                if "fk_bonus_disbursements_payroll_run_id" in bonus_fks:
                    batch_op.drop_constraint("fk_bonus_disbursements_payroll_run_id", type_="foreignkey")
                if op.f("ix_bonus_disbursements_payroll_run_id") in bonus_idx:
                    batch_op.drop_index(op.f("ix_bonus_disbursements_payroll_run_id"))
                batch_op.drop_column("payroll_run_id")

    if "leave_plans" in existing_tables:
        plan_cols = {c["name"] for c in inspector.get_columns("leave_plans")}
        if "is_paid" in plan_cols:
            with op.batch_alter_table("leave_plans") as batch_op:
                batch_op.drop_column("is_paid")

    for table in ("payslip_adjustments", "payroll_day_decisions", "late_permissions", "payroll_policies"):
        if table in existing_tables:
            op.drop_table(table)
