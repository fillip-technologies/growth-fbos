"""Pydantic schemas for Salary Structure, Payroll Runs, Payslips, and Reimbursements."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LateMethod = Literal["none", "per_count", "fixed", "minutes"]
LateDecision = Literal["allowed", "counted"]
LatePermissionScope = Literal["company", "unit", "worker"]
AdjustmentKind = Literal["earning", "deduction"]


# ---------------------------------------------------------
# Salary Structure
# ---------------------------------------------------------
class SalaryStructureCreate(BaseModel):
    worker_id: uuid.UUID
    currency: str = "INR"
    basic_salary: Decimal = Field(..., ge=0)
    hra: Decimal = Field(default=Decimal("0.0"), ge=0)
    special_allowance: Decimal = Field(default=Decimal("0.0"), ge=0)
    pf_deduction: Decimal = Field(default=Decimal("0.0"), ge=0)
    pt_deduction: Decimal = Field(default=Decimal("0.0"), ge=0)
    tds_tax: Decimal = Field(default=Decimal("0.0"), ge=0)
    gross_monthly: Decimal = Field(..., ge=0)
    annual_ctc: Decimal = Field(..., ge=0)
    effective_from: date  # Supports past joining dates or historical back-dating
    is_current: bool = True


class SalaryStructureResponse(SalaryStructureCreate):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Reimbursements
# ---------------------------------------------------------
class ReimbursementClaimCreate(BaseModel):
    worker_id: uuid.UUID
    category: str = "travel"  # travel, food, broadband, medical, office_supplies, other
    amount: Decimal = Field(..., gt=0)
    currency: Optional[str] = None  # left out: the employee's salary currency
    spent_date: date  # Supports historical back-dated claims
    receipt_doc_id: Optional[uuid.UUID] = None
    description: str


class ReimbursementClaimResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    claim_code: str
    category: str
    amount: Decimal
    currency: str
    spent_date: date
    receipt_doc_id: Optional[uuid.UUID] = None
    description: str
    status: str
    approved_by: Optional[uuid.UUID] = None
    settled_in_payroll_run_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Payroll Runs & Payslips
# ---------------------------------------------------------
class PayrollRunCreate(BaseModel):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)


class PayslipResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    payroll_run_id: uuid.UUID
    worker_id: uuid.UUID
    year: int
    month: int
    payable_days: Decimal
    unpaid_days: Decimal
    basic_earned: Decimal
    allowances_earned: Decimal
    overtime_pay: Decimal
    reimbursements_pay: Decimal
    bonus_pay: Decimal
    post_allowance_pay: Decimal = Decimal("0.00")
    post_allowance_lines: Optional[list] = None
    gross_earned: Decimal
    pf_amount: Decimal = Decimal("0.00")
    pt_amount: Decimal = Decimal("0.00")
    tds_amount: Decimal = Decimal("0.00")
    total_deductions: Decimal
    late_count: int = 0
    late_allowed_count: int = 0
    half_days: Decimal = Decimal("0.00")
    unpaid_leave_days: Decimal = Decimal("0.00")
    attendance_cut: Decimal = Decimal("0.00")
    late_deduction: Decimal = Decimal("0.00")
    adjustment_earnings: Decimal = Decimal("0.00")
    adjustment_deductions: Decimal = Decimal("0.00")
    net_payable: Decimal
    currency: str
    pdf_doc_id: Optional[uuid.UUID] = None
    status: str
    created_at: datetime


class PayrollRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    payroll_code: str
    year: int
    month: int
    total_workers: int
    total_gross: Decimal
    total_net: Decimal
    total_deductions: Decimal
    status: str
    processed_by: Optional[uuid.UUID] = None
    calculated_at: Optional[datetime] = None
    approved_by: Optional[uuid.UUID] = None
    approved_at: Optional[datetime] = None
    posting_status: Optional[str] = None
    posting_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    payslips: Optional[List[PayslipResponse]] = None


# ---------------------------------------------------------
# Employee Self-Service Payslip (separate schema: no HR notes/reasons/actors)
# ---------------------------------------------------------
class EmployeeDayLeaveResponse(BaseModel):
    plan: str
    part: str
    paid: bool


class EmployeeDayLineResponse(BaseModel):
    date: date
    kind: str
    clock_in: Optional[datetime] = None
    clock_out: Optional[datetime] = None
    late_minutes: int = 0
    late: Optional[str] = None
    leave: List[EmployeeDayLeaveResponse] = Field(default_factory=list)
    cut_days: Decimal = Decimal("0")
    missing: bool = False


class EmployeeAdjustmentResponse(BaseModel):
    kind: AdjustmentKind
    label: str
    amount: Decimal


class EmployeePayslipResponse(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    payroll_run_id: uuid.UUID
    worker_id: uuid.UUID
    year: int
    month: int
    payable_days: Decimal
    unpaid_days: Decimal
    basic_earned: Decimal
    allowances_earned: Decimal
    overtime_pay: Decimal
    reimbursements_pay: Decimal
    bonus_pay: Decimal
    post_allowance_pay: Decimal = Decimal("0.00")
    post_allowance_lines: Optional[list] = None
    pf_amount: Decimal = Decimal("0.00")
    pt_amount: Decimal = Decimal("0.00")
    tds_amount: Decimal = Decimal("0.00")
    late_count: int = 0
    late_allowed_count: int = 0
    half_days: Decimal = Decimal("0.00")
    unpaid_leave_days: Decimal = Decimal("0.00")
    attendance_cut: Decimal = Decimal("0.00")
    late_deduction: Decimal = Decimal("0.00")
    adjustment_earnings: Decimal = Decimal("0.00")
    adjustment_deductions: Decimal = Decimal("0.00")
    gross_earned: Decimal
    total_deductions: Decimal
    net_payable: Decimal
    currency: str
    pdf_doc_id: Optional[uuid.UUID] = None
    status: str
    created_at: datetime
    day_lines: Optional[List[EmployeeDayLineResponse]] = None
    adjustments: List[EmployeeAdjustmentResponse] = Field(default_factory=list)


# ---------------------------------------------------------
# Payroll Policy
# ---------------------------------------------------------
class PayrollPolicyUpdate(BaseModel):
    late_method: LateMethod = "none"
    free_lates_per_month: int = Field(default=0, ge=0, le=31)
    lates_per_deduction: int = Field(default=3, ge=1, le=31)
    deduction_day_fraction: Decimal = Field(default=Decimal("0.50"), gt=0, le=5)
    fixed_amount_per_late: Decimal = Field(default=Decimal("0.00"), ge=0)
    half_day_cut: bool = False

    @model_validator(mode="after")
    def validate_policy(self) -> "PayrollPolicyUpdate":
        if self.late_method == "fixed" and self.fixed_amount_per_late <= 0:
            raise ValueError("fixed_amount_per_late must be greater than 0 when late_method is 'fixed'")
        return self


class PayrollPolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Optional[uuid.UUID] = None
    organization_id: uuid.UUID
    late_method: LateMethod = "none"
    free_lates_per_month: int = 0
    lates_per_deduction: int = 3
    deduction_day_fraction: Decimal = Decimal("0.50")
    fixed_amount_per_late: Decimal = Decimal("0.00")
    half_day_cut: bool = False
    updated_by: Optional[uuid.UUID] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ---------------------------------------------------------
# Late Permissions
# ---------------------------------------------------------
class LatePermissionCreate(BaseModel):
    scope: LatePermissionScope
    unit_id: Optional[uuid.UUID] = None
    worker_id: Optional[uuid.UUID] = None
    start_date: date
    end_date: date
    reason: str

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_scope_and_dates(self) -> "LatePermissionCreate":
        if self.scope == "company":
            if self.unit_id is not None or self.worker_id is not None:
                raise ValueError("company scope accepts neither unit_id nor worker_id")
        elif self.scope == "unit":
            if self.unit_id is None:
                raise ValueError("unit scope requires unit_id")
            if self.worker_id is not None:
                raise ValueError("unit scope must not include worker_id")
        elif self.scope == "worker":
            if self.worker_id is None:
                raise ValueError("worker scope requires worker_id")
            if self.unit_id is not None:
                raise ValueError("worker scope must not include unit_id")

        if self.end_date < self.start_date:
            raise ValueError("end_date cannot be earlier than start_date")
        if (self.end_date - self.start_date).days + 1 > 366:
            raise ValueError("A late permission cannot span more than 366 days")
        return self


class LatePermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    scope: LatePermissionScope
    unit_id: Optional[uuid.UUID] = None
    worker_id: Optional[uuid.UUID] = None
    worker_name: Optional[str] = None
    start_date: date
    end_date: date
    reason: str
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Day Decisions & Adjustments
# ---------------------------------------------------------
class DayDecisionUpdate(BaseModel):
    late_decision: Optional[LateDecision] = None
    leave_paid: Optional[bool] = None
    reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_decision(self) -> "DayDecisionUpdate":
        has_late = "late_decision" in self.model_fields_set
        has_leave = "leave_paid" in self.model_fields_set
        if not has_late and not has_leave:
            raise ValueError("Provide late_decision or leave_paid")

        cleaned_reason = self.reason.strip() if self.reason is not None else None
        is_setting = (has_late and self.late_decision is not None) or (
            has_leave and self.leave_paid is not None
        )
        if is_setting and not cleaned_reason:
            raise ValueError("reason is required when setting a decision")
        self.reason = cleaned_reason or None
        return self


class DayDecisionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    late_decision: Optional[LateDecision] = None
    leave_paid: Optional[bool] = None
    reason: Optional[str] = None
    decided_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


class PayslipAdjustmentCreate(BaseModel):
    kind: AdjustmentKind
    label: str = Field(..., max_length=128)
    amount: Decimal = Field(..., gt=0)
    reason: str

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("label must not be blank")
        return cleaned

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned


class PayslipAdjustmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    payroll_run_id: uuid.UUID
    worker_id: uuid.UUID
    kind: AdjustmentKind
    label: str
    amount: Decimal
    reason: Optional[str] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


# ---------------------------------------------------------
# Payroll Review & Worker Detail
# ---------------------------------------------------------
class PayrollRunSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    payroll_code: str
    year: int
    month: int
    total_workers: int
    total_gross: Decimal
    total_net: Decimal
    total_deductions: Decimal
    status: str
    processed_by: Optional[uuid.UUID] = None
    calculated_at: Optional[datetime] = None
    approved_by: Optional[uuid.UUID] = None
    approved_at: Optional[datetime] = None
    posting_status: Optional[str] = None
    posting_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class PayrollReviewTotals(BaseModel):
    total_workers: int
    total_gross: Decimal
    total_net: Decimal
    total_deductions: Decimal
    total_attendance_cut: Decimal = Decimal("0.00")
    total_late_deduction: Decimal = Decimal("0.00")
    total_adjustment_earnings: Decimal = Decimal("0.00")
    total_adjustment_deductions: Decimal = Decimal("0.00")


class UnpaidLeaveTypeItem(BaseModel):
    id: uuid.UUID
    name: str


class PayrollReviewWorkerItem(BaseModel):
    worker_id: uuid.UUID
    code: Optional[str] = None
    name: str
    unit_id: Optional[uuid.UUID] = None
    payslip: Optional[PayslipResponse] = None
    issues: List[str] = Field(default_factory=list)


class PayrollRunReviewResponse(BaseModel):
    run: PayrollRunSummaryResponse
    totals: PayrollReviewTotals
    needs_recalculation: bool
    unpaid_leave_types: List[UnpaidLeaveTypeItem] = Field(default_factory=list)
    workers: List[PayrollReviewWorkerItem] = Field(default_factory=list)


class PayrollReviewWorkerRef(BaseModel):
    worker_id: uuid.UUID
    code: Optional[str] = None
    name: str
    unit_id: Optional[uuid.UUID] = None
    status: str


class PayrollDayLineDetail(BaseModel):
    date: date
    kind: str
    attendance_id: Optional[uuid.UUID] = None
    clock_in: Optional[datetime] = None
    clock_out: Optional[datetime] = None
    late_minutes: int = 0
    late: Optional[str] = None
    late_reason: Optional[str] = None
    leave: List[EmployeeDayLeaveResponse] = Field(default_factory=list)
    cut_days: Decimal = Decimal("0")
    missing: bool = False
    note: Optional[str] = None
    decision: Optional[DayDecisionResponse] = None


class PayrollWorkerBonusItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    bonus_type: str
    amount: Decimal
    currency: str
    payout_month: str
    reason: str
    status: str
    payroll_run_id: Optional[uuid.UUID] = None
    requested_by: Optional[uuid.UUID] = None
    approved_by: Optional[uuid.UUID] = None
    created_at: datetime


class PayrollWorkerClaimItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    claim_code: str
    category: str
    amount: Decimal
    currency: str
    spent_date: date
    description: str
    status: str
    settled_in_payroll_run_id: Optional[uuid.UUID] = None
    approved_by: Optional[uuid.UUID] = None
    created_at: datetime


class PayrollWorkerOvertimeItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    work_date: date
    raw_extra_minutes: int
    rounded_overtime_hours: Decimal
    compensation_type: str
    rate_multiplier: Decimal
    status: str
    reason: Optional[str] = None
    approved_by: Optional[uuid.UUID] = None
    created_at: datetime


class PayrollWorkerDetailResponse(BaseModel):
    run: PayrollRunSummaryResponse
    worker: PayrollReviewWorkerRef
    needs_recalculation: bool
    payslip: Optional[PayslipResponse] = None
    day_lines: List[PayrollDayLineDetail] = Field(default_factory=list)
    salary: Optional[SalaryStructureResponse] = None
    adjustments: List[PayslipAdjustmentResponse] = Field(default_factory=list)
    bonuses: List[PayrollWorkerBonusItem] = Field(default_factory=list)
    claims: List[PayrollWorkerClaimItem] = Field(default_factory=list)
    overtime: List[PayrollWorkerOvertimeItem] = Field(default_factory=list)
    policy: PayrollPolicyResponse
