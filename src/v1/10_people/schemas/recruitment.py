"""Pydantic schemas for Recruitment and ATS."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator


# ---------------------------------------------------------
# Job Requisitions
# ---------------------------------------------------------
class JobRequisitionCreate(BaseModel):
    title: str = Field(..., max_length=255)
    position_id: Optional[uuid.UUID] = None
    department: Optional[str] = None
    location: Optional[str] = None
    employment_type: str = "full_time"
    hiring_manager_id: Optional[uuid.UUID] = None
    recruiter_id: Optional[uuid.UUID] = None
    openings_count: int = Field(default=1, ge=1)
    job_description: Optional[str] = None
    target_start_date: Optional[date] = None


class JobRequisitionUpdate(BaseModel):
    title: Optional[str] = None
    department: Optional[str] = None
    location: Optional[str] = None
    employment_type: Optional[str] = None
    openings_count: Optional[int] = None
    job_description: Optional[str] = None
    target_start_date: Optional[date] = None
    status: Optional[str] = None


class JobRequisitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    requisition_code: str
    position_id: Optional[uuid.UUID] = None
    title: str
    department: Optional[str] = None
    location: Optional[str] = None
    employment_type: str
    hiring_manager_id: Optional[uuid.UUID] = None
    recruiter_id: Optional[uuid.UUID] = None
    openings_count: int
    filled_count: int
    job_description: Optional[str] = None
    job_description_id: Optional[uuid.UUID] = None  # the designation's job description version it was made from
    target_start_date: Optional[date] = None
    status: str
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Candidates
# ---------------------------------------------------------
class CandidateCreate(BaseModel):
    first_name: str = Field(..., max_length=128)
    last_name: Optional[str] = Field("", max_length=128)
    email: EmailStr
    phone: Optional[str] = None
    resume_doc_id: Optional[uuid.UUID] = None
    linkedin_url: Optional[str] = None
    source: Optional[str] = "career_site"
    tags: List[str] = Field(default_factory=list)


class CandidateUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    resume_doc_id: Optional[uuid.UUID] = None
    linkedin_url: Optional[str] = None
    source: Optional[str] = None
    tags: Optional[List[str]] = None


class CandidateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    phone: Optional[str] = None
    resume_doc_id: Optional[uuid.UUID] = None
    linkedin_url: Optional[str] = None
    source: Optional[str] = None
    tags: List[str]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------
# Applications & Scorecards
# ---------------------------------------------------------
class JobApplicationCreate(BaseModel):
    candidate_id: uuid.UUID
    requisition_id: uuid.UUID


# An application's pipeline, in order; "rejected" can be reached from any stage.
APPLICATION_STAGES = ("applied", "screening", "interview", "selected", "offer", "hired", "rejected")


class StageTransitionRequest(BaseModel):
    stage: str  # one of APPLICATION_STAGES
    rejection_reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_stage(self) -> "StageTransitionRequest":
        if self.stage not in APPLICATION_STAGES:
            raise ValueError(f"stage must be one of {', '.join(APPLICATION_STAGES)}")
        return self


class JobApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    candidate_id: uuid.UUID
    requisition_id: uuid.UUID
    current_stage: str
    status: str
    rejection_reason: Optional[str] = None
    rating: Optional[Decimal] = None
    applied_at: datetime
    created_at: datetime
    updated_at: datetime


class ScorecardCreate(BaseModel):
    stage_name: str
    interviewer_name: str
    interviewer_id: Optional[uuid.UUID] = None
    overall_recommendation: str = Field(..., description="strong_yes, yes, neutral, no, strong_no")
    attribute_ratings: Dict[str, Any] = Field(default_factory=dict)
    feedback_notes: Optional[str] = None
    is_blinded: bool = True

    @model_validator(mode="after")
    def validate_recommendation(self) -> "ScorecardCreate":
        valid = {"strong_yes", "yes", "neutral", "no", "strong_no"}
        if self.overall_recommendation not in valid:
            raise ValueError(f"overall_recommendation must be one of {valid}")
        return self


class ScorecardResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    application_id: uuid.UUID
    stage_name: str
    interviewer_name: str
    interviewer_id: Optional[uuid.UUID] = None
    overall_recommendation: str
    attribute_ratings: Dict[str, Any]
    feedback_notes: Optional[str] = None
    is_blinded: bool
    created_at: datetime


# ---------------------------------------------------------
# Offers & Onboarding
# ---------------------------------------------------------
class JobOfferCreate(BaseModel):
    candidate_id: uuid.UUID
    position_id: Optional[uuid.UUID] = None
    base_annual_salary: Decimal = Field(..., ge=0)
    sign_on_bonus: Decimal = Field(default=Decimal("0.0"), ge=0)
    currency: str = "INR"
    expected_start_date: date
    out_of_band_reason: Optional[str] = None
    offer_letter_doc_id: Optional[uuid.UUID] = None
    status: Literal["draft", "approved", "sent"] = "sent"


class JobOfferResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    application_id: uuid.UUID
    candidate_id: uuid.UUID
    position_id: Optional[uuid.UUID] = None
    base_annual_salary: Decimal
    sign_on_bonus: Decimal
    currency: str
    expected_start_date: date
    is_out_of_band: bool
    out_of_band_reason: Optional[str] = None
    offer_letter_doc_id: Optional[uuid.UUID] = None
    status: Literal["draft", "approved", "sent"] = "sent"
    status: str
    created_at: datetime
    updated_at: datetime


class OnboardCandidateRequest(BaseModel):
    work_email: EmailStr
    date_of_joining: Optional[date] = None  # Supports past joining dates for back-dated records!
    custom_worker_code: Optional[str] = None


# ---------------------------------------------------------
# Interviews
# ---------------------------------------------------------
class InterviewCreate(BaseModel):
    round_name: str = Field(..., min_length=1, max_length=64)
    interviewer_worker_id: uuid.UUID
    scheduled_at: datetime
    duration_minutes: int = Field(default=60, ge=5, le=480)
    location: Optional[str] = Field(None, max_length=255)


class InterviewUpdate(BaseModel):
    scheduled_at: Optional[datetime] = None
    duration_minutes: Optional[int] = Field(None, ge=5, le=480)
    location: Optional[str] = Field(None, max_length=255)
    status: Optional[str] = Field(None, description="Only 'cancelled' can be set here.")

    @model_validator(mode="after")
    def validate_status(self) -> "InterviewUpdate":
        if self.status is not None and self.status != "cancelled":
            raise ValueError("status can only be set to 'cancelled'")
        return self


class InterviewFeedback(BaseModel):
    overall_recommendation: str = Field(..., description="strong_yes, yes, neutral, no, strong_no")
    attribute_ratings: Dict[str, Any] = Field(default_factory=dict)
    feedback_notes: Optional[str] = None

    @model_validator(mode="after")
    def validate_recommendation(self) -> "InterviewFeedback":
        valid = {"strong_yes", "yes", "neutral", "no", "strong_no"}
        if self.overall_recommendation not in valid:
            raise ValueError(f"overall_recommendation must be one of {valid}")
        return self


class InterviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    application_id: uuid.UUID
    round_name: str
    interviewer_worker_id: uuid.UUID
    interviewer_user_id: uuid.UUID
    interviewer_name: str
    scheduled_at: datetime
    duration_minutes: int
    location: Optional[str] = None
    status: str
    scorecard_id: Optional[uuid.UUID] = None
    # Filled in lists that span applications ("my interviews").
    candidate_name: Optional[str] = None
    job_title: Optional[str] = None
    requisition_id: Optional[uuid.UUID] = None
    job_description_id: Optional[uuid.UUID] = None
    created_at: datetime
