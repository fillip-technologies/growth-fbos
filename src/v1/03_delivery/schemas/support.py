"""Support desk & SLA (M6) schemas."""

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

TicketPriority = Literal["critical", "high", "medium", "low"]
TicketStatus = Literal[
    "open",
    "acknowledged",
    "in_progress",
    "waiting_customer",
    "resolved",
    "verified",
    "closed",
    "reopened",
]


class SupportSlaPolicyItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: TicketPriority
    response_hours: int = Field(..., ge=1, le=720)
    resolution_hours: int = Field(..., ge=1, le=2160)
    escalate_to_user_id: Optional[uuid.UUID] = None


class SupportSlaPolicySet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[SupportSlaPolicyItem] = Field(..., min_length=1, max_length=10)


class SupportSlaPolicyResponse(BaseModel):
    priority: str
    response_hours: int
    resolution_hours: int
    escalate_to_user_id: Optional[uuid.UUID] = None


class SupportTicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    client_id: Optional[uuid.UUID] = None
    contact_email: Optional[str] = Field(None, max_length=255)
    work_unit_id: Optional[uuid.UUID] = None
    fixly_visit_id: Optional[uuid.UUID] = None
    amc_id: Optional[uuid.UUID] = None
    assigned_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    category: str = Field("general", min_length=1, max_length=50)
    priority: TicketPriority = "medium"


class SupportTicketUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    work_unit_id: Optional[uuid.UUID] = None
    fixly_visit_id: Optional[uuid.UUID] = None
    amc_id: Optional[uuid.UUID] = None
    assigned_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    category: Optional[str] = Field(None, min_length=1, max_length=50)
    priority: Optional[TicketPriority] = None
    status: Optional[Literal["acknowledged", "in_progress", "waiting_customer"]] = None


class TicketAssign(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignee_user_id: Optional[uuid.UUID] = None
    assigned_unit_id: Optional[uuid.UUID] = None


class TicketCommentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(..., min_length=1, max_length=10000)
    is_internal: bool = False


class TicketEscalate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    escalate_to_user_id: Optional[uuid.UUID] = None
    note: Optional[str] = Field(None, max_length=2000)


class TicketResolve(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution_note: Optional[str] = Field(None, max_length=5000)


class TicketVerify(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verified_by_name: Optional[str] = Field(None, max_length=150)
    csat_rating: Optional[int] = Field(None, ge=1, le=5)
    csat_comment: Optional[str] = Field(None, max_length=2000)


class TicketSurvey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    csat_rating: int = Field(..., ge=1, le=5)
    csat_comment: Optional[str] = Field(None, max_length=2000)


class TicketCommentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    author_user_id: Optional[uuid.UUID] = None
    author_name: Optional[str] = None
    is_internal: bool
    body: str
    created_at: datetime


class SupportTicketAmcRef(BaseModel):
    id: uuid.UUID
    amc_no: Optional[str] = None
    covered: bool
    over_limit: bool


class SupportTicketKbArticleRef(BaseModel):
    id: uuid.UUID
    number: str
    title: str
    audience: str
    kind: str


class SupportTicketResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    ticket_no: str
    subject: str
    description: Optional[str] = None
    client_id: Optional[uuid.UUID] = None
    contact_email: Optional[str] = None
    work_unit_id: Optional[uuid.UUID] = None
    fixly_visit_id: Optional[uuid.UUID] = None
    amc_id: Optional[uuid.UUID] = None
    amc: Optional[SupportTicketAmcRef] = None
    assigned_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    requester_user_id: Optional[uuid.UUID] = None
    category: str
    priority: str
    status: str
    sla_status: str
    sla_response_due_at: datetime
    sla_resolution_due_at: datetime
    first_responded_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    verified_by_customer_at: Optional[datetime] = None
    verified_by_name: Optional[str] = None
    closed_at: Optional[datetime] = None
    escalation_level: int
    escalated_at: Optional[datetime] = None
    csat_rating: Optional[int] = None
    csat_comment: Optional[str] = None
    version: int
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
    comments: list[TicketCommentResponse] = []
    kb_articles: list[SupportTicketKbArticleRef] = []


class SupportSummaryResponse(BaseModel):
    total: int
    open_count: int
    resolved_or_closed: int
    breached_count: int
    at_risk_count: int
    escalated_count: int
    linked_fixly_visits: int
    avg_csat_rating: Optional[float] = None
