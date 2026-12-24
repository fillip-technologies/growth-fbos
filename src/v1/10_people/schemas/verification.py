"""Request and response schemas for employee background verification."""

from datetime import date
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.attendance import UtcDateTime
from schemas.letters import ScanUpload

CheckType = Literal["identity", "address", "education", "employment", "reference"]
CheckStatus = Literal["open", "verified", "mismatch", "could_not_verify", "not_needed"]
OverallResult = Literal["consent_needed", "in_progress", "mismatch", "incomplete", "verified"]
EmployeeCheckStage = Literal["waiting", "in_progress", "finished"]


# --- Requests ---------------------------------------------------------------------------------


class EmployeeConsentRequest(BaseModel):
    wording_version: str = Field(..., min_length=1, max_length=40)


class PaperConsentRequest(BaseModel):
    given_on: Optional[date] = None
    note: Optional[str] = Field(None, max_length=2000)
    scan: Optional[ScanUpload] = None
    wording_version: Optional[str] = Field(None, max_length=40)


class VerificationCheckUpdate(BaseModel):
    status: CheckStatus
    details: Optional[dict[str, Any]] = None
    note: Optional[str] = Field(None, max_length=2000)
    education_entry_id: Optional[uuid.UUID] = None


# --- Responses: HR ----------------------------------------------------------------------------


class IdentityEvidenceItem(BaseModel):
    document_type: str
    label: str
    status: str
    verified_at: Optional[UtcDateTime] = None
    # Masked last-4 only when caller holds can_see_numbers; never the full number.
    number_masked: Optional[str] = None


class EducationEvidenceItem(BaseModel):
    id: uuid.UUID
    level: str
    institution: str
    board: Optional[str] = None
    stream: Optional[str] = None
    degree: Optional[str] = None
    specialisation: Optional[str] = None
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    still_studying: bool
    status: str
    version: int
    checked_at: Optional[UtcDateTime] = None


class VerificationConsentResponse(BaseModel):
    id: uuid.UUID
    wording_version: str
    method: str
    given_at: UtcDateTime
    recorded_by: uuid.UUID
    note: Optional[str] = None
    has_scan: bool
    scan_file_name: Optional[str] = None
    withdrawn_at: Optional[UtcDateTime] = None
    withdrawn_by: Optional[uuid.UUID] = None


class VerificationProofInfo(BaseModel):
    file_name: str
    mime_type: str


class VerificationCheckItemResponse(BaseModel):
    id: Optional[uuid.UUID] = None
    check_type: str
    label: str
    item_key: str = ""
    education_entry_id: Optional[uuid.UUID] = None
    education_entry: Optional[EducationEvidenceItem] = None
    item_version: Optional[int] = None
    stale: bool = False
    status: str
    details: Optional[dict[str, Optional[str]]] = None
    result_note: Optional[str] = None
    has_proof: bool = False
    proof: Optional[VerificationProofInfo] = None
    checked_by: Optional[uuid.UUID] = None
    checked_at: Optional[UtcDateTime] = None
    provider: Optional[str] = None


class HrVerificationResponse(BaseModel):
    worker_id: uuid.UUID
    has_login: bool
    overall_result: OverallResult
    wording_version: str
    wording: str
    active_consent: Optional[VerificationConsentResponse] = None
    consent_history: list[VerificationConsentResponse]
    checks: list[VerificationCheckItemResponse]
    education_checks: list[VerificationCheckItemResponse]
    identity_evidence: list[IdentityEvidenceItem]
    education_evidence: list[EducationEvidenceItem]
    can_manage: bool


# --- Responses: Employee self-service ---------------------------------------------------------
# Strictly omits notes, details, proof, who checked, recorded_by, scans, and mismatch outcomes.


class MyConsentStateResponse(BaseModel):
    active: bool
    wording_version: str
    wording: str
    method: Optional[str] = None
    given_at: Optional[UtcDateTime] = None
    withdrawn_at: Optional[UtcDateTime] = None


class MyVerificationCheckResponse(BaseModel):
    check_type: str
    label: str
    status: EmployeeCheckStage


class MyVerificationResponse(BaseModel):
    consent: MyConsentStateResponse
    checks: list[MyVerificationCheckResponse]
    finished: bool
