"""Pydantic schemas for Leave Plans, Accrual Ledger, and Leave Requests."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


AccrualFrequency = Literal["annual", "monthly", "quarterly"]


# ---------------------------------------------------------
# Leave Plans
# ---------------------------------------------------------
class LeavePlanCreate(BaseModel):
    code: str = Field(..., max_length=32)  # ANNUAL, SICK, CASUAL, COMP_OFF, PARENTAL
    name: str = Field(..., max_length=128)
    annual_quota: Decimal = Field(default=Decimal("12.0"), ge=0)
    accrual_frequency: str = "annual"
    carryforward_max: Decimal = Field(default=Decimal("5.0"), ge=0)
    is_encashable: bool = False


class LeavePlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    annual_quota: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("999.99"), max_digits=5, decimal_places=2)
    carryforward_max: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("999.99"), max_digits=5, decimal_places=2)
    accrual_frequency: Optional[AccrualFrequency] = None
    is_encashable: Optional[bool] = None

    @field_validator("name", "annual_quota", "carryforward_max", "accrual_frequency", "is_encashable", mode="before")
    @classmethod
    def _reject_null(cls, value):
        if value is None:
            raise ValueError("cannot be null")
        return value

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value


class LeavePlanResponse(LeavePlanCreate):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Ledger & Balance
# ---------------------------------------------------------
class BalanceAdjustmentRequest(BaseModel):
    """Allows setting opening balance or historical adjustments for existing employees."""
    worker_id: uuid.UUID
    leave_plan_id: uuid.UUID
    transaction_type: str = "opening_balance"  # opening_balance, accrual, adjustment, comp_off_credit
    units_days: Decimal  # Positive for credit, negative for deduction
    effective_date: date  # Allows past dates for historical records
    description: Optional[str] = None


class LeaveBalanceSummary(BaseModel):
    leave_plan_id: uuid.UUID
    plan_code: str
    plan_name: str
    current_balance: Decimal
    is_encashable: bool


class LeaveLedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    leave_plan_id: uuid.UUID
    transaction_type: str
    units_days: Decimal
    balance_after: Decimal
    reference_id: Optional[str] = None
    effective_date: date
    description: Optional[str] = None
    created_at: datetime


# ---------------------------------------------------------
# Leave Requests
# ---------------------------------------------------------
class LeaveRequestCreate(BaseModel):
    worker_id: uuid.UUID
    leave_plan_id: uuid.UUID
    start_date: date  # Supports past dates for historical leave entries
    end_date: date
    days_count: Decimal = Field(..., gt=0)
    reason: str

    @model_validator(mode="after")
    def validate_leave_dates(self) -> "LeaveRequestCreate":
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot be earlier than start_date")
        if self.days_count > (self.end_date - self.start_date).days + 1:
            raise ValueError("days_count cannot be more than the days from start_date to end_date")
        if (self.days_count * 2) % 1 != 0:
            raise ValueError("days_count is counted in whole or half days")
        return self


class LeaveRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    leave_plan_id: uuid.UUID
    start_date: date
    end_date: date
    days_count: Decimal
    reason: str
    status: str
    approved_by: Optional[uuid.UUID] = None
    # The employee's name (on the list), and the control request the request waits on (C4.3).
    worker_name: Optional[str] = None
    approval_request_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
