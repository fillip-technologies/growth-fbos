"""Policy & SOP management (M5) reusing GovernancePolicy & PolicyAcknowledgement."""

import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

PolicyKind = Literal["policy", "sop"]
PolicyStatus = Literal["draft", "active", "retired"]


class PolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100)
    title: str = Field(..., min_length=1, max_length=255)
    kind: PolicyKind = "policy"
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None
    publish: bool = False


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    kind: Optional[PolicyKind] = None
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None


class PolicyVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Optional[PolicyKind] = None
    category: Optional[str] = Field(None, max_length=100)
    summary: Optional[str] = Field(None, max_length=2000)
    content: Optional[str] = Field(None, max_length=50000)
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
    document_id: Optional[uuid.UUID] = None
    effective_from: Optional[date] = None
    review_by: Optional[date] = None
    owner_user_id: uuid.UUID
    status: str
    acknowledgement_count: int = 0
    acknowledged_by_me: bool = False
    versions: list[PolicyVersionResponse] = []
