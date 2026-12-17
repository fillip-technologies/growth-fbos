"""Training courses, sessions, enrolments, certificates and training needs."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

CourseCategory = Literal["technical", "soft_skills", "compliance", "security", "onboarding", "leadership", "other"]
CourseDelivery = Literal["classroom", "online", "on_the_job", "external"]
CourseStatus = Literal["active", "retired"]
SessionStatus = Literal["planned", "open", "in_progress", "completed", "cancelled"]
EnrollmentStatus = Literal["nominated", "enrolled", "attended", "completed", "failed", "no_show", "cancelled"]
EnrollmentResult = Literal["completed", "failed"]
NeedPriority = Literal["low", "medium", "high"]
NeedSource = Literal["appraisal", "manager", "self", "hr", "job_requirement"]
NeedStatus = Literal["open", "planned", "done", "dropped"]


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean_skill_codes(codes: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in codes:
        code = (raw or "").strip()
        if code and code not in seen:
            seen.add(code)
            cleaned.append(code)
    return cleaned


def _web_link(value: Optional[str]) -> Optional[str]:
    """A course link must be an http(s) address: the website renders it as a link."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if not text.lower().startswith(("https://", "http://")):
        raise ValueError("link_url must start with http:// or https://")
    return text


class CourseCreate(BaseModel):
    # Left out or blank: the server assigns the next free code (TRN-0001, TRN-0002, ...).
    code: Optional[str] = Field(None, max_length=100)
    title: str = Field(min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=8000)
    category: CourseCategory
    delivery: CourseDelivery
    provider: Optional[str] = Field(None, max_length=255)
    duration_hours: Decimal = Field(gt=0, max_digits=6, decimal_places=2)
    validity_months: Optional[int] = Field(None, ge=1, le=600)
    skill_codes: list[str] = Field(default_factory=list)
    link_url: Optional[str] = Field(None, max_length=500)

    @field_validator("link_url")
    @classmethod
    def _link_is_web(cls, value: Optional[str]) -> Optional[str]:
        return _web_link(value)

    @field_validator("title")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("cannot be empty")
        return stripped

    @field_validator("skill_codes")
    @classmethod
    def _normalize_skills(cls, value: list[str]) -> list[str]:
        return _clean_skill_codes(value)

    @field_validator("code")
    @classmethod
    def _strip_optional_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class CourseUpdate(BaseModel):
    version: int = Field(ge=1)
    code: Optional[str] = Field(None, min_length=1, max_length=100)
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=8000)
    category: Optional[CourseCategory] = None
    delivery: Optional[CourseDelivery] = None
    provider: Optional[str] = Field(None, max_length=255)
    duration_hours: Optional[Decimal] = Field(None, gt=0, max_digits=6, decimal_places=2)
    validity_months: Optional[int] = Field(None, ge=1, le=600)
    skill_codes: Optional[list[str]] = None
    link_url: Optional[str] = Field(None, max_length=500)
    status: Optional[CourseStatus] = None

    @field_validator("link_url")
    @classmethod
    def _link_is_web(cls, value: Optional[str]) -> Optional[str]:
        return _web_link(value)

    @field_validator("code", "title")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("cannot be empty")
        return stripped

    @field_validator("skill_codes")
    @classmethod
    def _normalize_skills(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        return _clean_skill_codes(value) if value is not None else None


class CourseResponse(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    description: Optional[str] = None
    category: str
    delivery: str
    provider: Optional[str] = None
    duration_hours: float
    validity_months: Optional[int] = None
    skill_codes: list[str]
    link_url: Optional[str] = None
    status: str
    version: int
    created_at: datetime
    updated_at: datetime


class CourseRef(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    category: str
    delivery: str
    duration_hours: float
    validity_months: Optional[int] = None
    status: str


class SessionCreate(BaseModel):
    course_id: uuid.UUID
    title: Optional[str] = Field(None, max_length=255)
    starts_at: datetime
    ends_at: datetime
    location: Optional[str] = Field(None, max_length=255)
    trainer_user_id: Optional[uuid.UUID] = None
    trainer_name: Optional[str] = Field(None, max_length=255)
    capacity: Optional[int] = Field(None, ge=1, le=10000)
    unit_ids: list[uuid.UUID] = Field(default_factory=list)
    status: Literal["planned", "open"] = "planned"
    notes: Optional[str] = Field(None, max_length=4000)

    @model_validator(mode="after")
    def _validate_dates(self) -> "SessionCreate":
        if _as_utc(self.ends_at) <= _as_utc(self.starts_at):
            raise ValueError("ends_at must be after starts_at")
        return self


class SessionUpdate(BaseModel):
    version: Optional[int] = Field(None, ge=1)
    title: Optional[str] = Field(None, max_length=255)
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    location: Optional[str] = Field(None, max_length=255)
    trainer_user_id: Optional[uuid.UUID] = None
    trainer_name: Optional[str] = Field(None, max_length=255)
    capacity: Optional[int] = Field(None, ge=1, le=10000)
    unit_ids: Optional[list[uuid.UUID]] = None
    status: Optional[Literal["planned", "open", "in_progress", "completed"]] = None
    notes: Optional[str] = Field(None, max_length=4000)


class SessionCancel(BaseModel):
    reason: str = Field(min_length=1, max_length=4000)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("cannot be empty")
        return stripped


class SessionResponse(BaseModel):
    id: uuid.UUID
    course_id: uuid.UUID
    course: CourseRef
    title: Optional[str] = None
    starts_at: datetime
    ends_at: datetime
    location: Optional[str] = None
    trainer_user_id: Optional[uuid.UUID] = None
    trainer_name: Optional[str] = None
    capacity: Optional[int] = None
    unit_ids: list[uuid.UUID]
    status: str
    notes: Optional[str] = None
    cancellation_reason: Optional[str] = None
    enrolled_count: int
    version: int
    created_at: datetime
    updated_at: datetime


class WorkerMiniRef(BaseModel):
    id: uuid.UUID
    name: str
    worker_code: Optional[str] = None
    unit_id: Optional[uuid.UUID] = None


class EnrollmentCreate(BaseModel):
    worker_id: Optional[uuid.UUID] = None
    need_id: Optional[uuid.UUID] = None


class AttendanceItem(BaseModel):
    enrollment_id: uuid.UUID
    status: Literal["attended", "no_show"]


class EnrollmentComplete(BaseModel):
    result: EnrollmentResult
    score: Optional[Decimal] = Field(None, ge=0, le=100, max_digits=5, decimal_places=2)
    completed_at: Optional[datetime] = None
    certificate_number: Optional[str] = Field(None, max_length=100)
    certificate_issued_on: Optional[date] = None
    certificate_expires_on: Optional[date] = None
    certificate_document_id: Optional[uuid.UUID] = None


class EnrollmentFeedback(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=4000)


class EnrollmentResponse(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    course_id: uuid.UUID
    course_code: str
    course_title: str
    course_category: str
    duration_hours: float
    session_title: Optional[str] = None
    session_starts_at: datetime
    session_ends_at: datetime
    session_location: Optional[str] = None
    worker_id: uuid.UUID
    worker: WorkerMiniRef
    user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    source: str
    need_id: Optional[uuid.UUID] = None
    status: str
    nominated_by: Optional[uuid.UUID] = None
    score: Optional[float] = None
    completed_at: Optional[datetime] = None
    feedback_rating: Optional[int] = None
    feedback_comment: Optional[str] = None
    certificate_number: Optional[str] = None
    certificate_issued_on: Optional[date] = None
    certificate_expires_on: Optional[date] = None
    certificate_document_id: Optional[uuid.UUID] = None
    version: int
    created_at: datetime
    updated_at: datetime


class EnrollmentListResponse(BaseModel):
    data: list[EnrollmentResponse]


class TrainingNeedCreate(BaseModel):
    worker_id: Optional[uuid.UUID] = None
    course_id: Optional[uuid.UUID] = None
    topic: Optional[str] = Field(None, max_length=255)
    priority: NeedPriority = "medium"
    source: Optional[NeedSource] = None
    appraisal_id: Optional[uuid.UUID] = None
    note: Optional[str] = Field(None, max_length=4000)
    due_by: Optional[date] = None

    @field_validator("topic")
    @classmethod
    def _strip_topic(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @model_validator(mode="after")
    def _course_or_topic(self) -> "TrainingNeedCreate":
        if self.course_id is None and not self.topic:
            raise ValueError("give either course_id or topic")
        return self


class TrainingNeedUpdate(BaseModel):
    version: Optional[int] = Field(None, ge=1)
    priority: Optional[NeedPriority] = None
    note: Optional[str] = Field(None, max_length=4000)
    due_by: Optional[date] = None
    status: Optional[Literal["dropped"]] = None
    closed_note: Optional[str] = Field(None, max_length=4000)


class TrainingNeedResponse(BaseModel):
    id: uuid.UUID
    worker_id: uuid.UUID
    worker: WorkerMiniRef
    unit_id: Optional[uuid.UUID] = None
    course_id: Optional[uuid.UUID] = None
    course_code: Optional[str] = None
    course_title: Optional[str] = None
    topic: Optional[str] = None
    priority: str
    source: str
    appraisal_id: Optional[uuid.UUID] = None
    raised_by: uuid.UUID
    note: Optional[str] = None
    status: str
    closed_by_enrollment_id: Optional[uuid.UUID] = None
    closed_note: Optional[str] = None
    due_by: Optional[date] = None
    version: int
    created_at: datetime
    updated_at: datetime


# --- Person training record & summary (TS3) -----------------------------------


class WorkerTrainingEnrollment(EnrollmentResponse):
    skill_codes: list[str] = Field(default_factory=list)
    validity_months: Optional[int] = None
    certificate_expired: bool = False
    certificate_expires_soon: bool = False


class WorkerTrainingRecord(BaseModel):
    worker: WorkerMiniRef
    hours_completed_this_year: float
    hours_completed_all_time: float
    enrollments: list[WorkerTrainingEnrollment]
    open_needs: list[TrainingNeedResponse]


class TrainingUnitSummary(BaseModel):
    unit_id: Optional[uuid.UUID] = None
    people_trained: int
    hours: float
    completed: int
    failed: int
    no_show: int
    completion_rate: Optional[float] = None
    open_needs_by_priority: dict[str, int]


class TrainingCategorySummary(BaseModel):
    category: str
    people_trained: int
    hours: float
    completed: int
    failed: int
    no_show: int
    completion_rate: Optional[float] = None


class ExpiringCertificateItem(BaseModel):
    enrollment_id: uuid.UUID
    worker_id: uuid.UUID
    worker: WorkerMiniRef
    unit_id: Optional[uuid.UUID] = None
    course_id: uuid.UUID
    course_code: str
    course_title: str
    certificate_number: Optional[str] = None
    certificate_issued_on: Optional[date] = None
    certificate_expires_on: date
    certificate_document_id: Optional[uuid.UUID] = None
    expired: bool
    expires_soon: bool
    days_until_expiry: int


class TrainingSummaryResponse(BaseModel):
    from_date: date
    to_date: date
    unit_id: Optional[uuid.UUID] = None
    include_sub_units: bool
    overall: TrainingUnitSummary
    units: list[TrainingUnitSummary]
    by_category: list[TrainingCategorySummary]
    certificates: list[ExpiringCertificateItem]
