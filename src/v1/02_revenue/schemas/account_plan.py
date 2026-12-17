import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import Money

AccountPlanStatus = Literal["draft", "active", "closed"]


class AccountPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_label: str = Field(..., min_length=1, max_length=100)
    objectives: Optional[str] = None
    revenue_target: Optional[Money] = None
    opportunities_to_grow: Optional[str] = None
    risks: Optional[str] = None
    relationship_notes: Optional[str] = None
    next_review_on: Optional[date] = None
    status: AccountPlanStatus = "draft"

    @field_validator("period_label")
    @classmethod
    def _strip_period(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("period_label must not be blank.")
        return cleaned


class AccountPlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(..., ge=1)
    objectives: Optional[str] = None
    revenue_target: Optional[Money] = None
    opportunities_to_grow: Optional[str] = None
    risks: Optional[str] = None
    relationship_notes: Optional[str] = None
    next_review_on: Optional[date] = None
    status: Optional[AccountPlanStatus] = None

    @model_validator(mode="after")
    def _validate_non_nulls(self) -> "AccountPlanUpdate":
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status cannot be null.")
        return self


class AccountReviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed_on: Optional[date] = None
    notes: str = Field(..., min_length=1)
    next_review_on: Optional[date] = None

    @field_validator("notes")
    @classmethod
    def _strip_notes(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("notes must not be blank.")
        return cleaned


class AccountReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_plan_id: uuid.UUID
    reviewed_on: date
    notes: str
    reviewer_user_id: uuid.UUID
    created_at: datetime


class AccountPlanResponse(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    period_label: str
    objectives: Optional[str] = None
    revenue_target: Optional[Money] = None
    opportunities_to_grow: Optional[str] = None
    risks: Optional[str] = None
    relationship_notes: Optional[str] = None
    next_review_on: Optional[date] = None
    status: str
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    reviews: list[AccountReviewResponse] = []
