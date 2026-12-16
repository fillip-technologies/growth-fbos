"""Appraisal cycles, appraisals and their lines, as the API takes and gives them."""

import uuid
from datetime import date, datetime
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
    compensation_revision_id: Optional[uuid.UUID] = None
    bonus_id: Optional[uuid.UUID] = None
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


class AppraisalCycleList(BaseModel):
    data: list[AppraisalCycleResponse]


class AppraisalList(BaseModel):
    data: list[AppraisalResponse]
