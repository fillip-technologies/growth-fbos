"""Request and response shapes for disciplinary cases (HR and employee self-service)."""

from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field, field_validator

from schemas.attendance import UtcDateTime

DESCRIPTION_MAX = 5000
INTERNAL_NOTE_MAX = 5000
REPLY_MAX = 5000
REASON_MAX = 5000
WITHDRAW_REASON_MAX = 2000

CaseCategory = Literal["attendance", "misconduct", "performance", "policy_breach", "safety", "other"]
CaseDecision = Literal["no_action", "verbal_warning", "written_warning", "final_warning"]
EmployeeCaseStatus = Literal["awaiting_reply", "under_review", "closed", "withdrawn"]


def _require_non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be blank")
    return stripped


def _optional_non_blank(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be blank")
    return stripped


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class DisciplinaryCaseCreate(BaseModel):
    worker_id: uuid.UUID
    category: CaseCategory
    incident_date: date
    description: str = Field(..., min_length=1, max_length=DESCRIPTION_MAX)
    internal_note: Optional[str] = Field(None, max_length=INTERNAL_NOTE_MAX)

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)

    @field_validator("internal_note")
    @classmethod
    def _clean_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


class DisciplinaryCaseUpdate(BaseModel):
    category: Optional[CaseCategory] = None
    incident_date: Optional[date] = None
    description: Optional[str] = Field(None, max_length=DESCRIPTION_MAX)
    internal_note: Optional[str] = Field(None, max_length=INTERNAL_NOTE_MAX)

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: Optional[str]) -> Optional[str]:
        return _optional_non_blank(value)

    @field_validator("internal_note")
    @classmethod
    def _clean_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


class AskExplanationRequest(BaseModel):
    reply_due_date: date


class CaseReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=REPLY_MAX)

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class RecordReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=REPLY_MAX)
    replied_on: date

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class DecideCaseRequest(BaseModel):
    decision: CaseDecision
    reason: str = Field(..., min_length=1, max_length=REASON_MAX)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class WithdrawCaseRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=WITHDRAW_REASON_MAX)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class CaseLetterSummary(BaseModel):
    id: uuid.UUID
    letter_type: str
    number: Optional[str] = None
    status: str


class EarlierActiveWarning(BaseModel):
    id: uuid.UUID
    code: str
    decision: str
    active_until: date


class CaseActions(BaseModel):
    ask_explanation: bool
    record_reply: bool
    decide: bool
    withdraw: bool
    edit: bool
    decide_blocked_reason: Optional[str] = None


class DisciplinaryCaseListItem(BaseModel):
    """List row without free-text fields."""

    id: uuid.UUID
    code: str
    worker_id: uuid.UUID
    worker_name: str
    worker_code: Optional[str] = None
    category: str
    incident_date: date
    status: str
    reply_due_date: Optional[date] = None
    reply_overdue: bool
    decision: Optional[str] = None
    warning_issued_at: Optional[UtcDateTime] = None
    active_until: Optional[date] = None
    is_active: bool
    created_at: UtcDateTime


class DisciplinaryCaseDetailResponse(DisciplinaryCaseListItem):
    description: str
    internal_note: Optional[str] = None
    reported_by: uuid.UUID
    notice_issued_by: Optional[uuid.UUID] = None
    notice_issued_at: Optional[UtcDateTime] = None
    reply_text: Optional[str] = None
    replied_at: Optional[UtcDateTime] = None
    reply_recorded_by: Optional[uuid.UUID] = None
    decision_reason: Optional[str] = None
    decided_by: Optional[uuid.UUID] = None
    decided_at: Optional[UtcDateTime] = None
    active_months: Optional[int] = None
    withdrawn_by: Optional[uuid.UUID] = None
    withdrawn_at: Optional[UtcDateTime] = None
    withdraw_reason: Optional[str] = None
    updated_at: UtcDateTime
    letters: list[CaseLetterSummary]
    earlier_active_warnings: list[EarlierActiveWarning]
    actions: CaseActions


class MyDisciplinaryCaseListItem(BaseModel):
    """Employee-facing list row: never exposes HR metadata, internal notes or undelivered decisions."""

    id: uuid.UUID
    code: str
    category: str
    incident_date: date
    status: EmployeeCaseStatus
    reply_due_date: Optional[date] = None
    decision: Optional[str] = None
    warning_issued_at: Optional[UtcDateTime] = None
    active_until: Optional[date] = None
    is_active: bool


class MyDisciplinaryCaseDetailResponse(MyDisciplinaryCaseListItem):
    description: str
    reply_text: Optional[str] = None
    replied_at: Optional[UtcDateTime] = None
    decision_reason: Optional[str] = None
