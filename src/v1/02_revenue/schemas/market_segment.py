import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import Money


class MarketSegmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Left out or blank: the server assigns the next free code (SEG-0001, SEG-0002, ...).
    code: Optional[str] = Field(None, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Must not be blank.")
        return cleaned

    @field_validator("code")
    @classmethod
    def _strip_optional_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None

    @field_validator("description")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class MarketSegmentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Optional[str] = Field(None, min_length=1, max_length=100)
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    archived: Optional[bool] = None

    @field_validator("code", "name")
    @classmethod
    def _strip_non_empty(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Must not be blank.")
        return cleaned

    @field_validator("description")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _validate_non_nulls(self) -> "MarketSegmentUpdate":
        for field_name in ("code", "name", "archived"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class MarketSegmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: Optional[str] = None
    archived: bool
    created_at: datetime
    updated_at: datetime


class MarketSegmentSummaryRow(BaseModel):
    segment_id: Optional[uuid.UUID] = None
    code: Optional[str] = None
    name: str
    archived: bool = False
    customers: int
    key_accounts: int
    open_leads: int
    open_pipeline: Money
    opportunities_won: int
    opportunities_lost: int


class MarketSegmentSummaryResponse(BaseModel):
    currency: str
    mixed_currencies: bool
    rows: list[MarketSegmentSummaryRow]
