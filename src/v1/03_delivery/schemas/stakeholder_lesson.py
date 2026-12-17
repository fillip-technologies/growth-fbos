import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import UserRef

Level = Literal["low", "medium", "high"]
Cadence = Literal["weekly", "fortnightly", "monthly", "milestones", "as_needed"]
LessonCategory = Literal["planning", "scope", "people", "customer", "technical", "vendor", "quality", "other"]
LessonKind = Literal["went_well", "to_improve"]


def _clean_opt(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _clean_req(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Must not be blank.")
    return cleaned


class StakeholderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: Optional[uuid.UUID] = None
    client_contact_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(None, max_length=255)
    organisation: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    role: Optional[str] = Field(None, max_length=255)
    influence: Level = "medium"
    interest: Level = "medium"
    how_to_keep_informed: Optional[str] = None
    cadence: Cadence = "monthly"
    notes: Optional[str] = None

    @field_validator("name", "organisation", "email", "phone", "role", "how_to_keep_informed", "notes")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        return _clean_opt(value)

    @model_validator(mode="after")
    def _user_or_name(self) -> "StakeholderCreate":
        has_user = self.user_id is not None
        has_name = self.name is not None
        if has_user == has_name:
            raise ValueError("Provide either user_id or name, never both or neither.")
        return self


class StakeholderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: Optional[uuid.UUID] = None
    client_contact_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(None, max_length=255)
    organisation: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    role: Optional[str] = Field(None, max_length=255)
    influence: Optional[Level] = None
    interest: Optional[Level] = None
    how_to_keep_informed: Optional[str] = None
    cadence: Optional[Cadence] = None
    notes: Optional[str] = None

    @field_validator("name", "organisation", "email", "phone", "role", "how_to_keep_informed", "notes")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        return _clean_opt(value)

    @model_validator(mode="after")
    def _non_nulls(self) -> "StakeholderUpdate":
        for field_name in ("influence", "interest", "cadence"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class StakeholderResponse(BaseModel):
    id: uuid.UUID
    work_unit_id: uuid.UUID
    user_id: Optional[uuid.UUID] = None
    user: Optional[UserRef] = None
    client_contact_id: Optional[uuid.UUID] = None
    name: Optional[str] = None
    organisation: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None
    influence: str
    interest: str
    how_to_keep_informed: Optional[str] = None
    cadence: str
    notes: Optional[str] = None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class LessonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    what_happened: str = Field(..., min_length=1)
    what_to_do_next_time: str = Field(..., min_length=1)
    category: LessonCategory = "other"
    kind: LessonKind = "went_well"
    tags: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("title", "what_happened", "what_to_do_next_time")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        return _clean_req(value)

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            tag = raw.strip().lower()
            if tag and tag not in seen:
                seen.add(tag)
                cleaned.append(tag[:50])
        return cleaned


class LessonUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    what_happened: Optional[str] = Field(None, min_length=1)
    what_to_do_next_time: Optional[str] = Field(None, min_length=1)
    category: Optional[LessonCategory] = None
    kind: Optional[LessonKind] = None
    tags: Optional[list[str]] = Field(None, max_length=20)

    @field_validator("title", "what_happened", "what_to_do_next_time")
    @classmethod
    def _strip_opt_req(cls, value: Optional[str]) -> Optional[str]:
        return _clean_req(value) if value is not None else None

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, values: Optional[list[str]]) -> Optional[list[str]]:
        if values is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            tag = raw.strip().lower()
            if tag and tag not in seen:
                seen.add(tag)
                cleaned.append(tag[:50])
        return cleaned

    @model_validator(mode="after")
    def _non_nulls(self) -> "LessonUpdate":
        for field_name in ("title", "what_happened", "what_to_do_next_time", "category", "kind", "tags"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class LessonResponse(BaseModel):
    id: uuid.UUID
    work_unit_id: uuid.UUID
    work_unit_code: str
    work_unit_name: str
    title: str
    what_happened: str
    what_to_do_next_time: str
    category: str
    kind: str
    tags: list[str] = Field(default_factory=list)
    author: UserRef
    recorded_at: datetime
    created_at: datetime
    updated_at: datetime
