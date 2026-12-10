"""Pydantic schemas for attendance grid import (W1 / AI-2..AI-4)."""

from datetime import date, datetime
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.worker_import import RowProblem, WorkerImportResponse, WorkerImportRowResponse

WEEKDAY_CODE_MAP = {
    "MO": 0,
    "MON": 0,
    "MONDAY": 0,
    "0": 0,
    "TU": 1,
    "TUE": 1,
    "TUESDAY": 1,
    "1": 1,
    "WE": 2,
    "WED": 2,
    "WEDNESDAY": 2,
    "2": 2,
    "TH": 3,
    "THU": 3,
    "THURSDAY": 3,
    "3": 3,
    "FR": 4,
    "FRI": 4,
    "FRIDAY": 4,
    "4": 4,
    "SA": 5,
    "SAT": 5,
    "SATURDAY": 5,
    "5": 5,
    "SU": 6,
    "SUN": 6,
    "SUNDAY": 6,
    "6": 6,
}

CANONICAL_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


class AttendanceHolidayItem(BaseModel):
    date: date
    is_half_day: bool = False


class AttendanceImportDefaultsResponse(BaseModel):
    month: int
    year: int
    weekly_off_days: list[int]
    holidays: list[AttendanceHolidayItem] = Field(default_factory=list)
    calendar_found: bool = False


class SuggestedWorkerHint(BaseModel):
    worker_id: uuid.UUID
    worker_code: Optional[str] = None
    display_name: str
    attendance_code: Optional[str] = None
    score: float


class UnmatchedCodeItem(BaseModel):
    row_no: int
    emp_code: str
    emp_name: Optional[str] = None
    suggested_worker: Optional[SuggestedWorkerHint] = None


class AttendanceImportCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    import_id: Optional[uuid.UUID] = None
    file_name: str = Field(..., min_length=1, max_length=255)
    month: Optional[int] = Field(default=None, ge=1, le=12)
    year: Optional[int] = Field(default=None, ge=2000, le=2100)
    weekly_off_days: Optional[list[int]] = None
    weekly_off_pattern: dict[str, list[int]] = Field(default_factory=dict)
    holidays: Optional[list[date]] = None
    replace_imported: bool = False
    code_map: dict[str, uuid.UUID] = Field(default_factory=dict)
    grid: list[list[Any]] = Field(..., min_length=1)

    @field_validator("weekly_off_days")
    @classmethod
    def _validate_weekdays(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        if v is None:
            return None
        seen: list[int] = []
        for day in v:
            if day < 0 or day > 6:
                raise ValueError(f"Weekday must be between 0 (Monday) and 6 (Sunday), got {day}.")
            if day not in seen:
                seen.append(day)
        return seen

    @field_validator("weekly_off_pattern")
    @classmethod
    def _validate_pattern(cls, v: dict[str, list[int]]) -> dict[str, list[int]]:
        cleaned: dict[str, list[int]] = {}
        for raw_key, occurrences in v.items():
            key = raw_key.strip().upper()
            if key not in WEEKDAY_CODE_MAP:
                raise ValueError(f"Unknown weekday code '{raw_key}' in weekly_off_pattern.")
            canonical = CANONICAL_WEEKDAY_CODES[WEEKDAY_CODE_MAP[key]]
            valid_occ: list[int] = []
            for n in occurrences:
                if n < 1 or n > 5:
                    raise ValueError(f"Nth weekday occurrence must be 1–5, got {n}.")
                if n not in valid_occ:
                    valid_occ.append(n)
            if valid_occ:
                cleaned[canonical] = sorted(valid_occ)
        return cleaned


class AttendanceDayPreview(BaseModel):
    day: int
    work_date: date
    raw: str
    status: Optional[str] = None
    write_action: Literal["create", "update", "skip", "error"]
    shift_id: Optional[uuid.UUID] = None
    clock_in_time: Optional[datetime] = None
    clock_out_time: Optional[datetime] = None
    working_minutes: Optional[int] = None
    is_late: bool = False
    late_minutes: int = 0
    is_weekly_off_day: bool = False
    worked_on_weekly_off: bool = False
    missing_out_punch: bool = False
    warnings: list[str] = Field(default_factory=list)
    error: Optional[str] = None


class AttendanceCounts(BaseModel):
    present: int = 0
    half_day: int = 0
    absent: int = 0
    weekly_off: int = 0
    holiday: int = 0
    skipped: int = 0
    late: int = 0
    missing_out_punch: int = 0
    worked_on_weekly_off: int = 0
    created_days: int = 0
    updated_days: int = 0


class AttendanceEmployeePreview(BaseModel):
    row_no: int
    emp_code: str
    emp_name: Optional[str] = None
    worker_id: Optional[uuid.UUID] = None
    worker_code: Optional[str] = None
    display_name: Optional[str] = None
    suggested_worker: Optional[SuggestedWorkerHint] = None
    action: str
    errors: list[RowProblem] = Field(default_factory=list)
    warnings: list[RowProblem] = Field(default_factory=list)
    counts: AttendanceCounts
    days: list[AttendanceDayPreview] = Field(default_factory=list)


class AttendanceImportCheckResponse(BaseModel):
    worker_import: WorkerImportResponse
    rows: list[WorkerImportRowResponse]
    month: int
    year: int
    detected_month: Optional[int] = None
    detected_year: Optional[int] = None
    day_numbers: list[int]
    weekly_off_days: list[int]
    weekly_off_pattern: dict[str, list[int]]
    replace_imported: bool
    holidays: list[date] = Field(default_factory=list)
    unmatched_codes: list[UnmatchedCodeItem] = Field(default_factory=list)
    employees: list[AttendanceEmployeePreview] = Field(default_factory=list)
    totals: AttendanceCounts
