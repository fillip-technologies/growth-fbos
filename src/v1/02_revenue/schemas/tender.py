"""Tender & bid management (M1): tenders, bid/no-bid checklist, document pack, EMD tracking, and win rates."""

import uuid
from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

TenderStatus = Literal[
    "draft",
    "evaluating",
    "no_bid",
    "preparing",
    "submitted",
    "shortlisted",
    "won",
    "lost",
    "cancelled",
]
EmdMode = Literal["dd", "bg", "online", "exemption", "none"]
EmdStatus = Literal["not_required", "pending", "paid", "refund_due", "refunded", "forfeited"]
ChecklistCategory = Literal["eligibility", "technical", "commercial", "compliance"]
DocSection = Literal["eligibility", "technical", "financial", "emd", "other"]


class TenderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tender_no: Optional[str] = Field(None, min_length=1, max_length=50)
    reference_no: str = Field(..., min_length=1, max_length=100)
    title: str = Field(..., min_length=1, max_length=255)
    authority_name: str = Field(..., min_length=1, max_length=255)
    client_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None

    currency: str = Field("INR", min_length=3, max_length=10)
    estimated_value: float = Field(0.0, ge=0)
    tender_fee: float = Field(0.0, ge=0)
    emd_amount: float = Field(0.0, ge=0)
    emd_mode: Optional[EmdMode] = None
    emd_status: Optional[EmdStatus] = None

    publish_date: Optional[date] = None
    prebid_date: Optional[datetime] = None
    submission_deadline: Optional[datetime] = None
    eligibility_notes: Optional[str] = Field(None, max_length=10000)


class TenderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_no: Optional[str] = Field(None, min_length=1, max_length=100)
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    authority_name: Optional[str] = Field(None, min_length=1, max_length=255)
    client_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None

    currency: Optional[str] = Field(None, min_length=3, max_length=10)
    estimated_value: Optional[float] = Field(None, ge=0)
    tender_fee: Optional[float] = Field(None, ge=0)
    emd_amount: Optional[float] = Field(None, ge=0)
    emd_mode: Optional[EmdMode] = None

    publish_date: Optional[date] = None
    prebid_date: Optional[datetime] = None
    submission_deadline: Optional[datetime] = None
    eligibility_notes: Optional[str] = Field(None, max_length=10000)
    technical_bid_summary: Optional[str] = Field(None, max_length=20000)
    financial_bid_amount: Optional[float] = Field(None, ge=0)
    status: Optional[Literal["draft", "evaluating"]] = None


class TenderDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["go", "no_go"]
    notes: Optional[str] = Field(None, max_length=5000)


class TenderChecklistItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: ChecklistCategory = "eligibility"
    criterion: str = Field(..., min_length=1, max_length=255)
    met: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=2000)


class TenderChecklistSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TenderChecklistItemInput] = Field(..., max_length=100)


class TenderDocumentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    section: DocSection = "technical"
    document_id: Optional[uuid.UUID] = None
    required: bool = True
    submitted: bool = False
    notes: Optional[str] = Field(None, max_length=2000)


class TenderDocumentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    section: Optional[DocSection] = None
    document_id: Optional[uuid.UUID] = None
    required: Optional[bool] = None
    submitted: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=2000)


class TenderEmdUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    emd_amount: Optional[float] = Field(None, ge=0)
    emd_mode: Optional[EmdMode] = None
    emd_status: EmdStatus
    emd_reference: Optional[str] = Field(None, max_length=100)
    emd_paid_at: Optional[date] = None
    emd_refunded_at: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=2000)


class TenderSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    technical_bid_summary: Optional[str] = Field(None, max_length=20000)
    financial_bid_amount: Optional[float] = Field(None, ge=0)


class TenderOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["shortlisted", "won", "lost", "cancelled"]
    awarded_value: Optional[float] = Field(None, ge=0)
    award_date: Optional[date] = None
    loss_reason: Optional[str] = Field(None, max_length=5000)


class TenderChecklistItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    seq: int
    category: str
    criterion: str
    met: Optional[bool] = None
    notes: Optional[str] = None


class TenderDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    section: str
    document_id: Optional[uuid.UUID] = None
    required: bool
    submitted: bool
    notes: Optional[str] = None
    created_at: datetime


class TenderEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_type: str
    actor_user_id: Optional[uuid.UUID] = None
    details: Optional[dict[str, Any]] = None
    created_at: datetime


class TenderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    tender_no: str
    reference_no: str
    title: str
    authority_name: str
    client_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None
    currency: str
    estimated_value: float
    tender_fee: float
    emd_amount: float
    emd_mode: Optional[str] = None
    emd_status: str
    emd_reference: Optional[str] = None
    emd_paid_at: Optional[date] = None
    emd_refunded_at: Optional[date] = None
    publish_date: Optional[date] = None
    prebid_date: Optional[datetime] = None
    submission_deadline: Optional[datetime] = None
    eligibility_notes: Optional[str] = None
    bid_decision: str
    bid_decision_notes: Optional[str] = None
    bid_decided_by: Optional[uuid.UUID] = None
    bid_decided_at: Optional[datetime] = None
    technical_bid_summary: Optional[str] = None
    technical_submitted_at: Optional[datetime] = None
    financial_bid_amount: Optional[float] = None
    financial_submitted_at: Optional[datetime] = None
    awarded_value: Optional[float] = None
    award_date: Optional[date] = None
    loss_reason: Optional[str] = None
    status: str
    version: int
    created_by_user_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
    checklist: list[TenderChecklistItemResponse] = []
    documents: list[TenderDocumentResponse] = []
    events: list[TenderEventResponse] = []


class TenderSummaryResponse(BaseModel):
    total: int
    draft_or_evaluating: int
    preparing: int
    submitted_or_shortlisted: int
    won: int
    lost: int
    no_bid: int
    cancelled: int
    win_rate_pct: Optional[float] = None
    total_estimated_value: float
    total_awarded_value: float
    emd_held_amount: float
