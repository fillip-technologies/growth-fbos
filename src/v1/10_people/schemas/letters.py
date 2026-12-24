"""Request and response shapes for HR letters and templates."""

from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field, field_validator

from schemas.attendance import UtcDateTime

LETTER_BODY_MAX = 20000
LETTER_SUBJECT_MAX = 255


def _reject_blank(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be blank")
    return stripped


class ScanUpload(BaseModel):
    file_name: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1)


class LetterDraftCreate(BaseModel):
    revision_id: uuid.UUID


class LetterUpdate(BaseModel):
    subject: Optional[str] = Field(None, max_length=LETTER_SUBJECT_MAX)
    body: Optional[str] = Field(None, max_length=LETTER_BODY_MAX)

    @field_validator("subject", "body")
    @classmethod
    def _not_blank(cls, value: Optional[str]) -> Optional[str]:
        return _reject_blank(value)


class IssueManyRequest(BaseModel):
    letter_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=50)


class IssueManyItem(BaseModel):
    letter_id: uuid.UUID
    ok: bool
    number: Optional[str] = None
    status: Optional[str] = None
    error_code: Optional[str] = None
    error: Optional[str] = None


class IssueManyResponse(BaseModel):
    results: list[IssueManyItem]


class RecordAcknowledgementRequest(BaseModel):
    method: Literal["paper", "refused"]
    note: Optional[str] = Field(None, max_length=2000)
    witness_name: Optional[str] = Field(None, max_length=255)
    acknowledged_on: Optional[date] = None
    scan: Optional[ScanUpload] = None


class FiledLetterCreate(BaseModel):
    worker_id: uuid.UUID
    letter_type: str = Field(..., min_length=1, max_length=30)
    subject: str = Field(..., min_length=1, max_length=LETTER_SUBJECT_MAX)
    letter_date: date
    file: ScanUpload

    @field_validator("subject")
    @classmethod
    def _subject_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class LetterAckResponse(BaseModel):
    id: uuid.UUID
    method: str
    recorded_by: uuid.UUID
    acknowledged_at: UtcDateTime
    note: Optional[str] = None
    witness_name: Optional[str] = None
    has_scan: bool
    file_sha256: Optional[str] = None


class LetterListItem(BaseModel):
    id: uuid.UUID
    worker_id: uuid.UUID
    worker_name: str
    worker_code: Optional[str] = None
    letter_type: str
    type_label: str
    number: Optional[str] = None
    status: str
    subject: str
    letter_date: Optional[date] = None
    issued_at: Optional[UtcDateTime] = None
    created_at: UtcDateTime


class LetterDetailResponse(LetterListItem):
    body: str
    missing_fields: list[str]
    template_version: int
    file_sha256: Optional[str] = None
    replaces_id: Optional[uuid.UUID] = None
    replaced_by_id: Optional[uuid.UUID] = None
    issued_by: Optional[uuid.UUID] = None
    has_file: bool
    acknowledgements: list[LetterAckResponse]
    can_manage: bool


class MyLetterAckResponse(BaseModel):
    """Employee-facing acknowledgement: never exposes HR's note or witness."""

    id: uuid.UUID
    method: str
    acknowledged_at: UtcDateTime
    has_scan: bool
    file_sha256: Optional[str] = None


class MyLetterListItem(BaseModel):
    id: uuid.UUID
    letter_type: str
    type_label: str
    number: Optional[str] = None
    status: str
    subject: str
    letter_date: Optional[date] = None
    issued_at: Optional[UtcDateTime] = None
    has_file: bool


class MyLetterDetailResponse(MyLetterListItem):
    body: str
    replaces_id: Optional[uuid.UUID] = None
    replaced_by_id: Optional[uuid.UUID] = None
    acknowledgements: list[MyLetterAckResponse]


class TemplateFieldItem(BaseModel):
    name: str
    label: str


class LetterTemplateResponse(BaseModel):
    letter_type: str
    label: str
    subject: str
    body: str
    version: int
    is_default: bool
    fields: list[TemplateFieldItem]
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[UtcDateTime] = None


class LetterTemplateUpdate(BaseModel):
    subject: str = Field(..., min_length=1, max_length=LETTER_SUBJECT_MAX)
    body: str = Field(..., min_length=1, max_length=LETTER_BODY_MAX)

    @field_validator("subject", "body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped
