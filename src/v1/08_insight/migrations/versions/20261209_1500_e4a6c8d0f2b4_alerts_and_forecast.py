"""M12 alert_events table (and idempotent analytics base tables guard)

Revision ID: e4a6c8d0f2b4
Revises: d2f4b6e8a0c2
Create Date: 2026-12-09 15:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e4a6c8d0f2b4"
down_revision: Union[str, None] = "d2f4b6e8a0c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "dim_date" not in tables:
        op.create_table(
            "dim_date",
            sa.Column("day", sa.Date(), primary_key=True),
            sa.Column("fiscal_year", sa.String(50), nullable=False),
            sa.Column("fiscal_quarter", sa.String(50), nullable=False),
            sa.Column("month", sa.String(50), nullable=False),
            sa.Column("is_working_day", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
        op.create_index("ix_dim_date_fiscal_year", "dim_date", ["fiscal_year"], unique=False)
    if "fact_revenue" not in tables:
        op.create_table(
            "fact_revenue",
            sa.Column("invoice_id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("client_id", UUID, nullable=False),
            sa.Column("vertical_id", UUID, nullable=True),
            sa.Column("issue_day", sa.Date(), nullable=False),
            sa.Column("taxable_amount", sa.Numeric(14, 2), nullable=False, server_default="0.00"),
            sa.Column("settled_amount", sa.Numeric(14, 2), nullable=False, server_default="0.00"),
            sa.Column("days_to_pay", sa.Integer(), nullable=True),
            sa.ForeignKeyConstraint(["issue_day"], ["dim_date.day"], ondelete="RESTRICT"),
        )
        op.create_index("ix_fact_revenue_organization_id", "fact_revenue", ["organization_id"], unique=False)
        op.create_index("ix_fact_revenue_issue_day", "fact_revenue", ["issue_day"], unique=False)
    if "metric_daily" not in tables:
        op.create_table(
            "metric_daily",
            sa.Column("day", sa.Date(), primary_key=True),
            sa.Column("organization_id", UUID, primary_key=True),
            sa.Column("metric_code", sa.String(100), primary_key=True),
            sa.Column("dimension_key", sa.String(100), primary_key=True, server_default="global"),
            sa.Column("value", sa.Numeric(14, 4), nullable=False),
        )
    if "alert_rules" not in tables:
        op.create_table(
            "alert_rules",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("metric_code", sa.String(100), nullable=False),
            sa.Column("condition", sa.JSON(), nullable=False),
            sa.Column("severity", sa.String(50), nullable=False, server_default="warning"),
            sa.Column("recipients_selector", sa.JSON(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
        op.create_index("ix_alert_rules_organization_id", "alert_rules", ["organization_id"], unique=False)
        op.create_index("ix_alert_rules_metric_code", "alert_rules", ["metric_code"], unique=False)

    if "alert_events" not in tables:
        op.create_table(
            "alert_events",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("rule_id", UUID, nullable=False),
            sa.Column("metric_code", sa.String(100), nullable=False),
            sa.Column("evaluated_day", sa.Date(), nullable=False),
            sa.Column("observed_value", sa.Numeric(14, 4), nullable=False),
            sa.Column("threshold_value", sa.Numeric(14, 4), nullable=False),
            sa.Column("operator", sa.String(32), nullable=False),
            sa.Column("severity", sa.String(50), nullable=False, server_default="warning"),
            sa.Column("status", sa.String(50), nullable=False, server_default="open"),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("acknowledged_by", UUID, nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["rule_id"], ["alert_rules.id"], ondelete="CASCADE"),
            sa.UniqueConstraint("rule_id", "evaluated_day", name="uq_alert_events_rule_day"),
        )
        op.create_index("ix_alert_events_organization_id", "alert_events", ["organization_id"], unique=False)
        op.create_index("ix_alert_events_rule_id", "alert_events", ["rule_id"], unique=False)
        op.create_index("ix_alert_events_metric_code", "alert_events", ["metric_code"], unique=False)
        op.create_index("ix_alert_events_evaluated_day", "alert_events", ["evaluated_day"], unique=False)
        op.create_index("ix_alert_events_org_status", "alert_events", ["organization_id", "status"], unique=False)


def downgrade() -> None:
    tables = _tables()
    if "alert_events" in tables:
        op.drop_index("ix_alert_events_org_status", table_name="alert_events")
        op.drop_index("ix_alert_events_evaluated_day", table_name="alert_events")
        op.drop_index("ix_alert_events_metric_code", table_name="alert_events")
        op.drop_index("ix_alert_events_rule_id", table_name="alert_events")
        op.drop_index("ix_alert_events_organization_id", table_name="alert_events")
        op.drop_table("alert_events")
