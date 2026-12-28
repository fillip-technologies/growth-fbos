"""Payroll, Compensation structure, and Expense Reimbursement models."""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship

from database.base import Base
from database.types import UUIDType


class SalaryStructure(Base):
    """
    Component-based salary breakdown for workers.
    `effective_from` allows historical records and back-dated salary adjustments.
    """
    __tablename__ = "salary_structures"

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=False, index=True)
    currency = Column(String(3), nullable=False, default="INR")
    basic_salary = Column(Numeric(14, 2), nullable=False)
    hra = Column(Numeric(14, 2), nullable=False, default=0.0)
    special_allowance = Column(Numeric(14, 2), nullable=False, default=0.0)
    pf_deduction = Column(Numeric(14, 2), nullable=False, default=0.0)
    pt_deduction = Column(Numeric(14, 2), nullable=False, default=0.0)
    tds_tax = Column(Numeric(14, 2), nullable=False, default=0.0)
    gross_monthly = Column(Numeric(14, 2), nullable=False)
    annual_ctc = Column(Numeric(14, 2), nullable=False)
    effective_from = Column(Date, nullable=False)  # Supports past joining dates or back-dated revisions
    is_current = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    worker = relationship("Worker")


class PayrollRun(Base):
    __tablename__ = "payroll_runs"
    __table_args__ = (
        UniqueConstraint("organization_id", "payroll_code", name="uq_payroll_runs_org_code"),
        UniqueConstraint("organization_id", "year", "month", name="uq_payroll_runs_org_period"),  # one run a month
    )

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    payroll_code = Column(String(64), nullable=False, index=True)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)  # 1 to 12
    total_workers = Column(Integer, nullable=False, default=0)
    total_gross = Column(Numeric(14, 2), nullable=False, default=0.0)
    total_net = Column(Numeric(14, 2), nullable=False, default=0.0)
    total_deductions = Column(Numeric(14, 2), nullable=False, default=0.0)
    status = Column(String(32), nullable=False, default="draft", index=True)  # draft, calculated, approved, disbursed
    processed_by = Column(UUIDType, nullable=True)
    calculated_at = Column(DateTime(timezone=True), nullable=True)
    source_signature = Column(String(64), nullable=True)  # what the calculation read; differs once that changes
    approved_by = Column(UUIDType, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    payslips = relationship("Payslip", back_populates="payroll_run", cascade="all, delete-orphan", lazy="selectin")


class Payslip(Base):
    __tablename__ = "payslips"

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    payroll_run_id = Column(UUIDType, ForeignKey("payroll_runs.id"), nullable=False, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=False, index=True)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)
    payable_days = Column(Numeric(5, 2), nullable=False)
    unpaid_days = Column(Numeric(5, 2), nullable=False, default=0.0)
    basic_earned = Column(Numeric(14, 2), nullable=False)
    allowances_earned = Column(Numeric(14, 2), nullable=False, default=0.0)
    overtime_pay = Column(Numeric(14, 2), nullable=False, default=0.0)
    reimbursements_pay = Column(Numeric(14, 2), nullable=False, default=0.0)
    bonus_pay = Column(Numeric(14, 2), nullable=False, default=0.0)
    # Allowances of the posts held this month (an acting or extra post), prorated by the days each was held.
    post_allowance_pay = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    post_allowance_lines = Column(JSON, nullable=True)  # [{title, post_type, days, amount}]
    gross_earned = Column(Numeric(14, 2), nullable=False)
    pf_amount = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    pt_amount = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    tds_amount = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    total_deductions = Column(Numeric(14, 2), nullable=False, default=0.0)
    late_count = Column(Integer, nullable=False, default=0, server_default="0")
    late_allowed_count = Column(Integer, nullable=False, default=0, server_default="0")
    half_days = Column(Numeric(5, 2), nullable=False, default=0.0, server_default="0")
    unpaid_leave_days = Column(Numeric(5, 2), nullable=False, default=0.0, server_default="0")
    attendance_cut = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    late_deduction = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    adjustment_earnings = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    adjustment_deductions = Column(Numeric(14, 2), nullable=False, default=0.0, server_default="0")
    day_lines = Column(JSON, nullable=True)
    net_payable = Column(Numeric(14, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="INR")
    pdf_doc_id = Column(UUIDType, nullable=True)
    status = Column(String(32), nullable=False, default="generated", index=True)  # generated, paid

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    payroll_run = relationship("PayrollRun", back_populates="payslips")
    worker = relationship("Worker")


class ReimbursementClaim(Base):
    __tablename__ = "reimbursement_claims"
    __table_args__ = (UniqueConstraint("organization_id", "claim_code", name="uq_reimbursement_claims_org_code"),)

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=False, index=True)
    claim_code = Column(String(64), nullable=False, index=True)
    category = Column(String(64), nullable=False)  # travel, food, broadband, medical, office_supplies, other
    amount = Column(Numeric(14, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="INR")
    spent_date = Column(Date, nullable=False)  # Past dates allowed for back-dated claims
    receipt_doc_id = Column(UUIDType, nullable=True)
    description = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="submitted", index=True)  # submitted, approved, rejected, settled
    approved_by = Column(UUIDType, nullable=True)
    settled_in_payroll_run_id = Column(UUIDType, ForeignKey("payroll_runs.id"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    worker = relationship("Worker")


class PayrollPolicy(Base):
    """Per-organization attendance and late-deduction rules for payroll."""

    __tablename__ = "payroll_policies"
    __table_args__ = (
        UniqueConstraint("organization_id", name="uq_payroll_policies_org"),
    )

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    late_method = Column(String(16), nullable=False, default="none", server_default="none")  # none, per_count, fixed, minutes
    free_lates_per_month = Column(Integer, nullable=False, default=0, server_default="0")
    lates_per_deduction = Column(Integer, nullable=False, default=3, server_default="3")
    deduction_day_fraction = Column(Numeric(4, 2), nullable=False, default=0.50, server_default="0.50")
    fixed_amount_per_late = Column(Numeric(14, 2), nullable=False, default=0.00, server_default="0.00")
    half_day_cut = Column(Boolean, nullable=False, default=False, server_default="0")
    updated_by = Column(UUIDType, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LatePermission(Base):
    """HR-granted late exemption covering the company, one unit, or one worker."""

    __tablename__ = "late_permissions"

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    scope = Column(String(16), nullable=False)  # company, unit, worker
    unit_id = Column(UUIDType, nullable=True, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=True, index=True)
    start_date = Column(Date, nullable=False, index=True)
    end_date = Column(Date, nullable=False, index=True)
    reason = Column(Text, nullable=False)
    created_by = Column(UUIDType, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    worker = relationship("Worker")


class PayrollDayDecision(Base):
    """HR override for one worker's late or leave-pay treatment on a single date."""

    __tablename__ = "payroll_day_decisions"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "worker_id", "work_date",
            name="uq_payroll_day_decisions_org_worker_date",
        ),
    )

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    late_decision = Column(String(16), nullable=True)  # null, allowed, counted
    leave_paid = Column(Boolean, nullable=True)  # null, true, false
    reason = Column(Text, nullable=True)
    decided_by = Column(UUIDType, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    worker = relationship("Worker")


class PayslipAdjustment(Base):
    """One-off earning or deduction kept on (payroll_run_id, worker_id) across recalculations."""

    __tablename__ = "payslip_adjustments"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_payslip_adjustments_amount_positive"),
    )

    id = Column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUIDType, nullable=False, index=True)
    payroll_run_id = Column(UUIDType, ForeignKey("payroll_runs.id"), nullable=False, index=True)
    worker_id = Column(UUIDType, ForeignKey("workers.id"), nullable=False, index=True)
    kind = Column(String(16), nullable=False)  # earning, deduction
    label = Column(String(128), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    reason = Column(Text, nullable=True)
    created_by = Column(UUIDType, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    payroll_run = relationship("PayrollRun")
    worker = relationship("Worker")
