import uuid
from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class AuditActorRef(BaseModel):
    type: str
    id: Optional[uuid.UUID] = None
    name: str


class AuditSubjectRef(BaseModel):
    type: str
    id: Optional[uuid.UUID] = None
    label: Optional[str] = None


class AuditChangeItem(BaseModel):
    field: str
    old: Optional[Any] = None
    new: Optional[Any] = None


class AuditContextData(BaseModel):
    ip: Optional[str] = None
    user_agent: Optional[str] = None
    request_id: Optional[str] = None
    correlation_id: Optional[str] = None


class AuditEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    occurred_at: datetime
    category: str
    source_service: str
    event_type: str
    action: str
    actor: AuditActorRef
    subject: AuditSubjectRef
    changes: list[AuditChangeItem]
    context: Optional[AuditContextData] = None
    severity: str


class AuditExportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: datetime = Field(alias="from")
    to: datetime
    category: Optional[str] = None
    subject_type: Optional[str] = None
    format: str


class AuditVerifyResult(BaseModel):
    date: date
    event_count: int
    expected_merkle_root: Optional[str]
    computed_merkle_root: str
    valid: bool
    archive_object_key: Optional[str] = None


class JobResponse(BaseModel):
    id: uuid.UUID
    status: str
    status_url: Optional[str] = None
    created_at: datetime


class AuditEventIn(BaseModel):
    """One action another service records (POST /internal/audit-events). The sender makes the id,
    so sending the same event again stores it once."""

    id: uuid.UUID
    organization_id: uuid.UUID
    occurred_at: datetime
    category: str = Field(..., min_length=1, max_length=100)  # approvals, access, payroll, sensitive_access, imports
    source_service: str = Field(..., min_length=1, max_length=100)
    event_type: str = Field(..., min_length=1, max_length=100)  # e.g. approval.decided
    action: str = Field(..., min_length=1, max_length=50)  # e.g. approve, reject, grant, view, import
    actor_type: str = Field("user", max_length=50)
    actor_id: Optional[uuid.UUID] = None
    actor_name: Optional[str] = Field(None, max_length=255)
    subject_type: str = Field(..., min_length=1, max_length=100)
    subject_id: Optional[uuid.UUID] = None
    subject_label: Optional[str] = Field(None, max_length=255)
    changes: list[AuditChangeItem] = Field(default_factory=list, max_length=100)
    context: Optional[AuditContextData] = None
    severity: Literal["info", "warning", "critical"] = "info"


class AuditEventBatch(BaseModel):
    events: list[AuditEventIn] = Field(..., min_length=1, max_length=100)


class AuditEventBatchResult(BaseModel):
    stored: int
    already_stored: int
