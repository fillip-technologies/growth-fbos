"""Schemas for enriching leads through Apollo (Part E)."""

from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.lead import LeadResponse

LeadPhoneStatus = Literal["pending", "revealed", "not_found", "failed", "withheld"]
LeadEnrichmentSkipReason = Literal[
    "not_found",
    "not_allowed",
    "closed",
    "already_enriched",
    "needs_details",
    "country_blocked",
    "do_not_contact",
    "in_progress",
]
NotStoredReason = Literal["country_rule", "do_not_contact"]


class LeadEnrichmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    title: Optional[str] = None
    linkedin_url: Optional[str] = None
    industry: Optional[str] = None
    employee_count: Optional[int] = None
    website: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    email_status: Optional[str] = None
    phone_status: Optional[LeadPhoneStatus] = None
    enriched_at: Optional[datetime] = None
    enriched_by: Optional[uuid.UUID] = None


class LeadEnrichmentSkip(BaseModel):
    lead_id: uuid.UUID
    reason: LeadEnrichmentSkipReason


class LeadEnrichmentPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lead_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=100)
    mobile: bool = False


class LeadEnrichmentPreviewResult(BaseModel):
    eligible: list[uuid.UUID]
    skipped: list[LeadEnrichmentSkip]
    max_credits: int
    remaining: int
    limit: int


class LeadEnrichRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mobile: bool = False


class LeadEnrichmentNotStored(BaseModel):
    field: Literal["email", "phone"]
    reason: NotStoredReason


class LeadEnrichResult(BaseModel):
    lead: LeadResponse
    enrichment: Optional[LeadEnrichmentResponse] = None
    filled: list[str] = Field(default_factory=list)
    credits_spent: int = 0
    found: bool = False
    already_enriched: bool = False
    not_stored: list[LeadEnrichmentNotStored] = Field(default_factory=list)
    phone_status: Optional[LeadPhoneStatus] = None
    retry_after_seconds: Optional[int] = None
