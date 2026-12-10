"""Pydantic schemas for Shifts, Daily Attendance, and Overtime."""

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Annotated, List, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def _in_utc(value: datetime) -> datetime:
    """Stored moments are UTC; the database hands them back without a zone (MySQL DATETIME)."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# A moment as attendance returns it: always with its zone (UTC), so a client shows it in local time.
UtcDateTime = Annotated[datetime, AfterValidator(_in_utc)]


# ---------------------------------------------------------
# Shifts
# ---------------------------------------------------------
class WorkShiftCreate(BaseModel):
    name: str = Field(..., max_length=128)
    start_time: time
    end_time: time
    grace_period_minutes: int = Field(default=15, ge=0)
    half_day_hours: Decimal = Field(default=Decimal("4.0"), ge=0)
    full_day_hours: Decimal = Field(default=Decimal("8.0"), ge=0)
    min_overtime_threshold_minutes: int = Field(default=30, ge=0)
    overtime_rounding_interval_minutes: int = Field(default=15, ge=1)
    is_overtime_eligible: bool = True
    is_default: bool = False


class WorkShiftResponse(WorkShiftCreate):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Daily Attendance
# ---------------------------------------------------------
WorkLocation = Literal["office", "field", "remote"]
AttendanceStatus = Literal["present", "half_day", "absent", "holiday", "weekly_off", "on_leave", "regularized"]
AttendanceSource = Literal["app", "manual", "import"]


class ClockInRequest(BaseModel):
    worker_id: uuid.UUID
    clock_in_time: Optional[datetime] = None  # None = now, or explicit time for back-dating
    work_location: Optional[WorkLocation] = None


class ClockOutRequest(BaseModel):
    worker_id: uuid.UUID
    clock_out_time: Optional[datetime] = None  # None = now, or explicit time
    notes: Optional[str] = None


class AttendanceRecordCreate(BaseModel):
    """Direct attendance entry for current employee imports and historical back-dating."""
    worker_id: uuid.UUID
    work_date: date  # Past date supported!
    clock_in_time: Optional[datetime] = None
    clock_out_time: Optional[datetime] = None
    shift_id: Optional[uuid.UUID] = None
    status: AttendanceStatus = "present"
    work_location: Optional[WorkLocation] = None
    notes: Optional[str] = None

    @model_validator(mode="after")
    def validate_clock_times(self) -> "AttendanceRecordCreate":
        if self.clock_in_time and self.clock_out_time:
            if self.clock_out_time < self.clock_in_time:
                raise ValueError("clock_out_time cannot be earlier than clock_in_time")
        return self


class DailyAttendanceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    shift_id: Optional[uuid.UUID] = None
    work_date: date
    clock_in_time: Optional[UtcDateTime] = None
    clock_out_time: Optional[UtcDateTime] = None
    working_minutes: int
    is_late: bool
    late_minutes: int
    status: str
    source: str = "app"
    work_location: Optional[str] = None
    notes: Optional[str] = None
    created_at: UtcDateTime
    updated_at: UtcDateTime


# ---------------------------------------------------------
# Overtime
# ---------------------------------------------------------
class OvertimeClaimCreate(BaseModel):
    worker_id: uuid.UUID
    work_date: date  # Supports back-dating!
    daily_attendance_id: Optional[uuid.UUID] = None
    raw_extra_minutes: Optional[int] = Field(default=None, ge=0)
    rounded_overtime_hours: Optional[Decimal] = Field(default=None, ge=0)
    compensation_type: str = "cash_overtime"  # cash_overtime or comp_off
    rate_multiplier: Decimal = Field(default=Decimal("1.5"), ge=0)
    project_task_id: Optional[uuid.UUID] = None
    reason: Optional[str] = None


class OvertimeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    # The employee's name, on the company-wide lists.
    worker_name: Optional[str] = None
    daily_attendance_id: Optional[uuid.UUID] = None
    work_date: date
    raw_extra_minutes: int
    rounded_overtime_hours: Decimal
    compensation_type: str
    rate_multiplier: Decimal
    status: str
    project_task_id: Optional[uuid.UUID] = None
    reason: Optional[str] = None
    approved_by: Optional[uuid.UUID] = None
    created_at: UtcDateTime
    updated_at: UtcDateTime


# ---------------------------------------------------------
# Regularization
# ---------------------------------------------------------
class AttendanceRegularizationCreate(BaseModel):
    worker_id: uuid.UUID
    work_date: date  # Past date supported!
    attendance_id: Optional[uuid.UUID] = None
    requested_clock_in: datetime
    requested_clock_out: datetime
    reason: str

    @model_validator(mode="after")
    def validate_requested_times(self) -> "AttendanceRegularizationCreate":
        if self.requested_clock_out < self.requested_clock_in:
            raise ValueError("requested_clock_out cannot be earlier than requested_clock_in")
        return self


class AttendanceRegularizationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    worker_id: uuid.UUID
    # The employee's name, on the company-wide lists.
    worker_name: Optional[str] = None
    attendance_id: Optional[uuid.UUID] = None
    work_date: date
    requested_clock_in: Optional[UtcDateTime] = None
    requested_clock_out: Optional[UtcDateTime] = None
    reason: str
    status: str
    approved_by: Optional[uuid.UUID] = None
    created_at: UtcDateTime
    updated_at: UtcDateTime
