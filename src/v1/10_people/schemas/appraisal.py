"""Appraisal cycles, appraisals and their lines, as the API takes and gives them."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

Rating = int  # 1 to 5, checked with Field(ge=1, le=5) where it is taken in
Stage = Literal["self", "manager", "review", "hr", "done", "cancelled"]

RATING_LABELS = {
    1: "Unsatisfactory",
    2: "Needs improvement",
    3: "Meets expectations",
    4: "Exceeds expectations",
    5: "Outstanding",
}


# --- Cycles -------------------------------------------------------------------


class _CycleDates(BaseModel):
    self_due: Optional[date] = None
    manager_due: Optional[date] = None
    review_due: Optional[date] = None
    final_due: Optional[date] = None


class AppraisalCycleCreate(_CycleDates):
    name: str = Field(min_length=1, max_length=255)
    period_start: date
    period_end: date
    duties_weight_pct: float = Field(60, ge=0, le=100)
    # The units whose people are in it (their home unit); empty: every active person.
    unit_ids: list[uuid.UUID] = Field(default_factory=list)

    @model_validator(mode="after")
    def _period_in_order(self) -> "AppraisalCycleCreate":
        if self.period_end < self.period_start:
            raise ValueError("period_end must be on or after period_start")
        return self


class AppraisalCycleUpdate(_CycleDates):
    """A draft cycle changes anything; an open one only its name and due dates."""

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    duties_weight_pct: Optional[float] = Field(None, ge=0, le=100)
    unit_ids: Optional[list[uuid.UUID]] = None


class AppraisalCycleResponse(BaseModel):
    id: uuid.UUID
    name: str
    period_start: date
    period_end: date
    self_due: Optional[date] = None
    manager_due: Optional[date] = None
    review_due: Optional[date] = None
    final_due: Optional[date] = None
    duties_weight_pct: float
    unit_ids: list[uuid.UUID]
    status: str
    opened_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    version: int
    # How many of its appraisals are at each stage (self, manager, review, hr, done, cancelled).
    counts: dict[str, int]


class CycleOpenResponse(BaseModel):
    cycle: AppraisalCycleResponse
    created: int
    # People put in without someone to rate them or without lines, so HR can fix it before the steps.
    without_manager: list[uuid.UUID]
    without_lines: list[uuid.UUID]
    kpis_available: bool


# --- Appraisals ---------------------------------------------------------------


class AppraisalLineResponse(BaseModel):
    id: uuid.UUID
    kind: str
    source_ref: Optional[str] = None
    kpi_target_id: Optional[uuid.UUID] = None
    area: Optional[str] = None
    title: str
    measure: Optional[str] = None
    target: Optional[str] = None
    weight: float
    self_rating: Optional[int] = None
    self_comment: Optional[str] = None
    manager_rating: Optional[int] = None
    manager_comment: Optional[str] = None


class PersonRef(BaseModel):
    worker_id: uuid.UUID
    name: str
    worker_code: Optional[str] = None


class AppraisalResponse(BaseModel):
    id: uuid.UUID
    cycle_id: uuid.UUID
    cycle_name: str
    employee: PersonRef
    employee_user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    job_title: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    stage: str
    # What the caller may do now: the step they can fill in, or nothing.
    my_part: Optional[Literal["self", "manager", "review", "hr"]] = None
    self_comment: Optional[str] = None
    manager_comment: Optional[str] = None
    review_comment: Optional[str] = None
    hr_comment: Optional[str] = None
    self_submitted_at: Optional[datetime] = None
    manager_submitted_at: Optional[datetime] = None
    reviewed_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    score: Optional[float] = None
    computed_rating: Optional[int] = None
    final_rating: Optional[int] = None
    rating_label: Optional[str] = None
    calibration_reason: Optional[str] = None
    # What the finished appraisal led to (AP5): the salary revision asked for (a role change, recorded as a
    # revision once approved) and the performance bonus, with where each stands; statuses on the single read.
    salary_change_id: Optional[uuid.UUID] = None
    salary_change_status: Optional[str] = None  # pending, approved, applied, rejected, cancelled, failed
    bonus_id: Optional[uuid.UUID] = None
    bonus_status: Optional[str] = None  # pending, approved, rejected, paid
    version: int
    lines: Optional[list[AppraisalLineResponse]] = None  # on the single read only


# --- The steps ----------------------------------------------------------------


class LineInput(BaseModel):
    """The caller's rating and comment on one line (self or manager, by the step they are at)."""

    id: uuid.UUID
    rating: Optional[int] = Field(None, ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=4000)


class AppraisalPartSave(BaseModel):
    lines: list[LineInput] = Field(default_factory=list)
    comment: Optional[str] = Field(None, max_length=8000)


class AppraisalPartSubmit(BaseModel):
    comment: Optional[str] = Field(None, max_length=8000)
    # HR's step only: the final rating, when it differs from the computed one, and why.
    final_rating: Optional[int] = Field(None, ge=1, le=5)
    calibration_reason: Optional[str] = Field(None, max_length=4000)


class AppraisalSendBack(BaseModel):
    reason: str = Field(min_length=1, max_length=4000)


class AppraisalPeopleUpdate(BaseModel):
    manager_user_id: Optional[uuid.UUID] = None
    reviewer_user_id: Optional[uuid.UUID] = None


class AppraisalCancel(BaseModel):
    reason: str = Field(min_length=1, max_length=4000)


# --- Link to pay (AP5) ----------------------------------------------------------


class AppraisalSalaryRevision(BaseModel):
    """The raise a finished appraisal leads to: one of increment_pct, increment_flat_amount or new_annual_ctc."""

    revision_type: str = Field("annual_hike", max_length=32)
    increment_pct: Optional[Decimal] = Field(None, gt=0, le=1000)
    increment_flat_amount: Optional[Decimal] = Field(None, gt=0)
    new_annual_ctc: Optional[Decimal] = Field(None, gt=0)
    effective_date: date
    # Left out: "<cycle> appraisal: <rating>".
    notes: Optional[str] = Field(None, max_length=4000)

    @model_validator(mode="after")
    def _one_amount(self) -> "AppraisalSalaryRevision":
        given = [v for v in (self.increment_pct, self.increment_flat_amount, self.new_annual_ctc) if v is not None]
        if len(given) != 1:
            raise ValueError("give exactly one of increment_pct, increment_flat_amount or new_annual_ctc")
        return self


class AppraisalBonus(BaseModel):
    amount: Decimal = Field(gt=0)
    currency: Optional[str] = Field(None, min_length=3, max_length=3)  # left out: the employee's salary currency
    payout_month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # YYYY-MM
    reason: Optional[str] = Field(None, max_length=4000)  # left out: "<cycle> appraisal: <rating>"


# --- Department summary (AP4) -----------------------------------------------------


class AppraisalGroupSummary(BaseModel):
    """One unit's appraisals in a cycle (unit_id null: people with no unit; on `overall`, everyone)."""

    unit_id: Optional[uuid.UUID] = None
    total: int
    stages: dict[str, int]
    # How many have each rating 1-5: the final rating once done, else the computed one (after the manager step).
    ratings: dict[str, int]
    rated: int
    average_score: Optional[float] = None
    # Finished appraisals whose final rating differs from the computed one.
    calibrated: int


class AppraisalCycleSummary(BaseModel):
    cycle_id: uuid.UUID
    # True: every appraisal in the cycle; false: only those the caller rates or reviews.
    complete: bool
    overall: AppraisalGroupSummary
    units: list[AppraisalGroupSummary]


class AppraisalCycleList(BaseModel):
    data: list[AppraisalCycleResponse]


class AppraisalList(BaseModel):
    data: list[AppraisalResponse]
