"""Request and response schemas for employee education, certificates, and additional documents."""

from datetime import date
from decimal import Decimal
from typing import Generic, Literal, Optional, TypeVar
import uuid

from pydantic import BaseModel, Field

from schemas.attendance import UtcDateTime

EducationLevel = Literal[
    "class_10",
    "class_12",
    "iti",
    "diploma",
    "graduation",
    "post_graduation",
    "phd",
    "other",
]
MarksType = Literal["percent", "cgpa"]
ExtraDocumentType = Literal["medical", "previous_job", "family", "other"]


# --- Requests ---------------------------------------------------------------------------------


class CredentialFileUpload(BaseModel):
    label: str = Field(..., min_length=1, max_length=40)
    file_name: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1)


class CredentialVerifyRequest(BaseModel):
    version: int = Field(..., ge=1)


class CredentialRejectRequest(BaseModel):
    version: int = Field(..., ge=1)
    reason: str = Field(..., min_length=1, max_length=500)


class EducationCreate(BaseModel):
    level: EducationLevel
    institution: str = Field(..., min_length=1, max_length=255)
    board: Optional[str] = Field(None, max_length=150)
    stream: Optional[str] = Field(None, max_length=100)
    degree: Optional[str] = Field(None, max_length=150)
    specialisation: Optional[str] = Field(None, max_length=150)
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    still_studying: bool = False
    marks_type: Optional[MarksType] = None
    marks_value: Optional[Decimal] = Field(None, max_digits=6, decimal_places=2)
    marks_out_of: Optional[Decimal] = Field(None, max_digits=6, decimal_places=2)
    roll_number: Optional[str] = Field(None, max_length=100)


class EducationUpdate(BaseModel):
    level: Optional[EducationLevel] = None
    institution: Optional[str] = Field(None, max_length=255)
    board: Optional[str] = Field(None, max_length=150)
    stream: Optional[str] = Field(None, max_length=100)
    degree: Optional[str] = Field(None, max_length=150)
    specialisation: Optional[str] = Field(None, max_length=150)
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    still_studying: Optional[bool] = None
    marks_type: Optional[MarksType] = None
    marks_value: Optional[Decimal] = Field(None, max_digits=6, decimal_places=2)
    marks_out_of: Optional[Decimal] = Field(None, max_digits=6, decimal_places=2)
    roll_number: Optional[str] = Field(None, max_length=100)


class CertificateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    issued_by: Optional[str] = Field(None, max_length=255)
    certificate_number: Optional[str] = Field(None, max_length=100)
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    link: Optional[str] = Field(None, max_length=500)


class CertificateUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    issued_by: Optional[str] = Field(None, max_length=255)
    certificate_number: Optional[str] = Field(None, max_length=100)
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    link: Optional[str] = Field(None, max_length=500)


class ExtraDocumentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    document_type: ExtraDocumentType
    note: Optional[str] = Field(None, max_length=5000)
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    hr_only: bool = False


class ExtraDocumentUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    document_type: Optional[ExtraDocumentType] = None
    note: Optional[str] = Field(None, max_length=5000)
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    hr_only: Optional[bool] = None


# --- Responses --------------------------------------------------------------------------------


class CredentialFileResponse(BaseModel):
    """Live file metadata returned on list and detail endpoints (never exposes document_id or sha256)."""

    id: uuid.UUID
    label: str
    file_name: str
    mime_type: str
    size: int
    uploaded_at: UtcDateTime
    can_remove: bool  # by the caller, if they may change the entry at all


class CredentialHistoryFileResponse(CredentialFileResponse):
    uploaded_by: uuid.UUID
    removed_by: Optional[uuid.UUID] = None
    removed_at: Optional[UtcDateTime] = None
    is_removed: bool


class _MyEntryBase(BaseModel):
    id: uuid.UUID
    status: str
    rejection_reason: Optional[str] = None
    version: int
    created_by_self: bool
    can_remove: bool  # by the caller, if they may change the entry at all
    created_at: UtcDateTime
    updated_at: UtcDateTime
    checked_at: Optional[UtcDateTime] = None
    files: list[CredentialFileResponse]


class _HrEntryBase(_MyEntryBase):
    added_by: uuid.UUID
    checked_by: Optional[uuid.UUID] = None


class _EducationFields(BaseModel):
    level: str
    institution: str
    board: Optional[str] = None
    stream: Optional[str] = None
    degree: Optional[str] = None
    specialisation: Optional[str] = None
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    still_studying: bool
    marks_type: Optional[str] = None
    marks_value: Optional[float] = None
    marks_out_of: Optional[float] = None
    roll_number: Optional[str] = None


class MyEducationResponse(_MyEntryBase, _EducationFields):
    pass


class HrEducationResponse(_HrEntryBase, _EducationFields):
    pass


class _CertificateFields(BaseModel):
    name: str
    issued_by: Optional[str] = None
    certificate_number: Optional[str] = None
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    is_expired: bool
    link: Optional[str] = None


class MyCertificateResponse(_MyEntryBase, _CertificateFields):
    pass


class HrCertificateResponse(_HrEntryBase, _CertificateFields):
    pass


class _ExtraDocumentFields(BaseModel):
    name: str
    document_type: str
    note: Optional[str] = None
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    is_expired: bool
    hr_only: bool


class MyExtraDocumentResponse(_MyEntryBase, _ExtraDocumentFields):
    pass


class HrExtraDocumentResponse(_HrEntryBase, _ExtraDocumentFields):
    pass


class TrainingCertificateResponse(BaseModel):
    enrollment_id: uuid.UUID
    course_id: uuid.UUID
    course_title: str
    course_code: str
    certificate_number: str
    issued_on: Optional[date] = None
    expires_on: Optional[date] = None
    is_expired: bool
    has_file: bool


class EarlierUploadResponse(BaseModel):
    file_name: Optional[str] = None
    status: str
    verified_at: Optional[UtcDateTime] = None
    read_only: bool = True


_EduT = TypeVar("_EduT", MyEducationResponse, HrEducationResponse)
_CertT = TypeVar("_CertT", MyCertificateResponse, HrCertificateResponse)
_DocT = TypeVar("_DocT", MyExtraDocumentResponse, HrExtraDocumentResponse)


class _CredentialsPayload(BaseModel, Generic[_EduT, _CertT, _DocT]):
    education: list[_EduT]
    certificates: list[_CertT]
    documents: list[_DocT]
    training_certificates: list[TrainingCertificateResponse]
    earlier_upload: Optional[EarlierUploadResponse] = None
    can_manage: bool
    can_verify: bool


class MyCredentialsResponse(_CredentialsPayload[MyEducationResponse, MyCertificateResponse, MyExtraDocumentResponse]):
    pass


class HrCredentialsResponse(_CredentialsPayload[HrEducationResponse, HrCertificateResponse, HrExtraDocumentResponse]):
    pass


class EducationHistoryResponse(HrEducationResponse):
    files: list[CredentialHistoryFileResponse]


class CertificateHistoryResponse(HrCertificateResponse):
    files: list[CredentialHistoryFileResponse]


class ExtraDocumentHistoryResponse(HrExtraDocumentResponse):
    files: list[CredentialHistoryFileResponse]
