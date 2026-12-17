import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import UserRef

CommitteeKind = Literal["board", "management", "audit", "other"]
CommitteeStatus = Literal["active", "dissolved"]
CommitteeMemberRole = Literal["chair", "secretary", "member"]


class CommitteeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Left out or blank: the server assigns the next free code (COM-0001, COM-0002, ...).
    code: Optional[str] = Field(None, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    mandate: Optional[str] = None
    kind: CommitteeKind = "management"
    meeting_frequency: Optional[str] = Field(None, max_length=100)
    chair_user_id: Optional[uuid.UUID] = None
    secretary_user_id: Optional[uuid.UUID] = None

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

    @field_validator("mandate", "meeting_frequency")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _distinct_chair_and_secretary(self) -> "CommitteeCreate":
        if (
            self.chair_user_id is not None
            and self.secretary_user_id is not None
            and self.chair_user_id == self.secretary_user_id
        ):
            raise ValueError("Chair and secretary must be different people.")
        return self


class CommitteeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(..., ge=1)
    code: Optional[str] = Field(None, min_length=1, max_length=100)
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    mandate: Optional[str] = None
    kind: Optional[CommitteeKind] = None
    meeting_frequency: Optional[str] = Field(None, max_length=100)
    status: Optional[CommitteeStatus] = None

    @field_validator("code", "name")
    @classmethod
    def _strip_non_empty(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Must not be blank.")
        return cleaned

    @field_validator("mandate", "meeting_frequency")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _validate_non_nulls(self) -> "CommitteeUpdate":
        for field_name in ("code", "name", "kind", "status"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class CommitteeMemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    role: CommitteeMemberRole = "member"
    from_date: Optional[date] = None
    to_date: Optional[date] = None

    @model_validator(mode="after")
    def _validate_dates(self) -> "CommitteeMemberCreate":
        if self.from_date is not None and self.to_date is not None and self.to_date < self.from_date:
            raise ValueError("to_date must be on or after from_date.")
        return self


class CommitteeMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Optional[CommitteeMemberRole] = None
    from_date: Optional[date] = None
    to_date: Optional[date] = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "CommitteeMemberUpdate":
        for field_name in ("role", "from_date"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class CommitteeMemberResponse(BaseModel):
    id: uuid.UUID
    committee_id: uuid.UUID
    user_id: uuid.UUID
    user: UserRef
    role: str
    from_date: date
    to_date: Optional[date] = None
    created_at: datetime
    updated_at: datetime


class CommitteeSummaryResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    mandate: Optional[str] = None
    kind: str
    meeting_frequency: Optional[str] = None
    status: str
    version: int
    chair: Optional[UserRef] = None
    secretary: Optional[UserRef] = None
    member_count: int
    created_at: datetime
    updated_at: datetime


class CommitteeDetailResponse(CommitteeSummaryResponse):
    members: list[CommitteeMemberResponse]
