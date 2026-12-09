"""Risk, compliance & internal audit (M9) schemas reusing ComplianceRequirement & ComplianceEvidence."""

import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

RiskCategory = Literal["operational", "security", "financial", "legal", "strategic"]
RiskStatus = Literal["open", "mitigating", "accepted", "closed"]
EvidenceStatus = Literal["approved", "rejected"]
ObsSeverity = Literal["high", "medium", "low"]
ObsStatus = Literal["open", "remediated", "verified", "closed"]


class ComplianceRequirementCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100)
    framework: str = Field(..., min_length=1, max_length=50)
    requirement: str = Field(..., min_length=1, max_length=5000)
    owner_user_id: Optional[uuid.UUID] = None
    frequency: str = Field("annual", min_length=1, max_length=50)
    next_due: Optional[date] = None


class ComplianceRequirementUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    framework: Optional[str] = Field(None, min_length=1, max_length=50)
    requirement: Optional[str] = Field(None, min_length=1, max_length=5000)
    owner_user_id: Optional[uuid.UUID] = None
    frequency: Optional[str] = Field(None, min_length=1, max_length=50)
    next_due: Optional[date] = None
    status: Optional[Literal["active", "inactive"]] = None


class ComplianceEvidenceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(..., min_length=1, max_length=50)
    document_id: Optional[uuid.UUID] = None


class ComplianceEvidenceReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: EvidenceStatus


class ComplianceEvidenceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    requirement_id: uuid.UUID
    period: str
    document_id: Optional[uuid.UUID] = None
    status: str
    reviewed_by: Optional[uuid.UUID] = None
    reviewed_at: Optional[datetime] = None


class ComplianceRequirementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    code: str
    framework: str
    requirement: str
    owner_user_id: uuid.UUID
    frequency: str
    next_due: Optional[date] = None
    status: str
    evidence_count: int = 0
    approved_count: int = 0


class RiskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=10000)
    category: RiskCategory = "operational"
    likelihood: int = Field(3, ge=1, le=5)
    impact: int = Field(3, ge=1, le=5)
    mitigation_plan: Optional[str] = Field(None, max_length=10000)
    owner_user_id: Optional[uuid.UUID] = None
    review_by: Optional[date] = None


class RiskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=10000)
    category: Optional[RiskCategory] = None
    likelihood: Optional[int] = Field(None, ge=1, le=5)
    impact: Optional[int] = Field(None, ge=1, le=5)
    residual_likelihood: Optional[int] = Field(None, ge=1, le=5)
    residual_impact: Optional[int] = Field(None, ge=1, le=5)
    mitigation_plan: Optional[str] = Field(None, max_length=10000)
    owner_user_id: Optional[uuid.UUID] = None
    review_by: Optional[date] = None
    status: Optional[RiskStatus] = None


class RiskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    risk_key: str
    title: str
    description: Optional[str] = None
    category: str
    likelihood: int
    impact: int
    inherent_score: int
    residual_likelihood: Optional[int] = None
    residual_impact: Optional[int] = None
    mitigation_plan: Optional[str] = None
    owner_user_id: uuid.UUID
    review_by: Optional[date] = None
    status: str
    created_at: datetime
    updated_at: datetime


class RiskSummaryResponse(BaseModel):
    total: int
    open_count: int
    high_risks: int
    medium_risks: int
    low_risks: int


class AuditObservationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_id: Optional[uuid.UUID] = None
    title: str = Field(..., min_length=1, max_length=255)
    finding: str = Field(..., min_length=1, max_length=10000)
    recommendation: Optional[str] = Field(None, max_length=5000)
    severity: ObsSeverity = "medium"
    owner_user_id: Optional[uuid.UUID] = None
    due_date: Optional[date] = None


class AuditObservationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Optional[ObsStatus] = None
    remediation_notes: Optional[str] = Field(None, max_length=5000)
    owner_user_id: Optional[uuid.UUID] = None
    due_date: Optional[date] = None


class AuditObservationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    audit_id: uuid.UUID
    requirement_id: Optional[uuid.UUID] = None
    obs_key: str
    title: str
    finding: str
    recommendation: Optional[str] = None
    severity: str
    owner_user_id: uuid.UUID
    due_date: Optional[date] = None
    remediation_notes: Optional[str] = None
    status: str
    verified_by: Optional[uuid.UUID] = None
    verified_at: Optional[datetime] = None
    created_at: datetime


class InternalAuditCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    framework: Optional[str] = Field(None, max_length=50)
    scope: Optional[str] = Field(None, max_length=5000)
    lead_auditor_id: Optional[uuid.UUID] = None
    scheduled_start: Optional[date] = None
    scheduled_end: Optional[date] = None


class InternalAuditUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    scope: Optional[str] = Field(None, max_length=5000)
    scheduled_start: Optional[date] = None
    scheduled_end: Optional[date] = None
    status: Optional[Literal["planned", "in_progress", "completed", "cancelled"]] = None


class InternalAuditResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    audit_no: str
    title: str
    framework: Optional[str] = None
    scope: Optional[str] = None
    lead_auditor_id: uuid.UUID
    scheduled_start: Optional[date] = None
    scheduled_end: Optional[date] = None
    status: str
    created_at: datetime
    observations: list[AuditObservationResponse] = []
