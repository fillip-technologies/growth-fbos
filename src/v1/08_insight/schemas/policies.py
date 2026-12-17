"""Policy & SOP management (M5 + SP1) reusing GovernancePolicy & PolicyAcknowledgement."""

from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

PolicyKind = Literal["policy", "sop"]
PolicyStatus = Literal["draft", "active", "retired"]
PolicyLinkTargetType = Literal["task_type", "workflow_definition"]


class PolicyStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    no: int = Field(..., ge=1, le=50)
    title: str = Field(..., min_length=1, max_length=255)
    detail: Optional[str] = Field(None, max_length=4000)
    role: Optional[str] = Field(None, max_length=100)

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Step title cannot be blank")
        return cleaned

    @field_validator("detail", "role")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class PolicyLinkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_type: PolicyLinkTargetType
    target_id: uuid.UUID
    label: str = Field(..., min_length=1, max_length=255)

    @field_validator("label")
    @classmethod
    def _label_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Link label cannot be blank")
        return cleaned


class PolicyLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_type: str
    target_id: uuid.UUID
    label: str
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


class PolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100)
    title: str = Field(..., min_length=1, max_length=255)
    kind: PolicyKind = "policy"
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
    steps: Optional[list[PolicyStep]] = Field(None, max_length=50)
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None
    owner_unit_id: Optional[uuid.UUID] = None
    audience_unit_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    acknowledgement_required: Optional[bool] = None
    publish: bool = False


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    kind: Optional[PolicyKind] = None
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
    steps: Optional[list[PolicyStep]] = Field(None, max_length=50)
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None
    owner_unit_id: Optional[uuid.UUID] = None
    audience_unit_ids: Optional[list[uuid.UUID]] = Field(None, max_length=100)
    acknowledgement_required: Optional[bool] = None


class PolicyVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Optional[PolicyKind] = None
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
    steps: Optional[list[PolicyStep]] = Field(None, max_length=50)
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    publish: bool = False


class PolicyVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_id: uuid.UUID
    version_no: int
    kind: str
    category: Optional[str] = None
    summary: Optional[str] = None
    content: Optional[str] = None
    steps: Optional[list[PolicyStep]] = None
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    status: str
    published_at: Optional[datetime] = None
    published_by: Optional[uuid.UUID] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


class PolicyAcknowledgementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_id: uuid.UUID
    user_id: uuid.UUID
    policy_version: int
    acknowledged_at: datetime


class PolicyAcknowledgedPerson(BaseModel):
    user_id: uuid.UUID
    name: str
    acknowledged_at: datetime


class PolicyPendingPerson(BaseModel):
    user_id: uuid.UUID
    name: str
    unit_id: Optional[uuid.UUID] = None


class PolicyAcknowledgementStatusResponse(BaseModel):
    version_no: int
    audience_size: int
    # False when identity had more people than one answer carries: the lists are not everyone.
    complete: bool = True
    acknowledged: list[PolicyAcknowledgedPerson]
    pending: list[PolicyPendingPerson]


class PolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    code: str
    title: str
    version_no: int
    kind: str
    category: Optional[str] = None
    summary: Optional[str] = None
    content: Optional[str] = None
    steps: Optional[list[PolicyStep]] = None
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: uuid.UUID
    owner_unit_id: Optional[uuid.UUID] = None
    audience_unit_ids: list[uuid.UUID] = Field(default_factory=list)
    acknowledgement_required: bool = False
    status: str
    acknowledgement_count: int = 0
    acknowledged_by_me: bool = False
    links: list[PolicyLinkResponse] = Field(default_factory=list)
    versions: list[PolicyVersionResponse] = Field(default_factory=list)
