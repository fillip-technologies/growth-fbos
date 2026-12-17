"""Knowledge base (C1) schemas."""

from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

KbAudience = Literal["internal", "customer"]
KbStatus = Literal["draft", "published", "archived"]
KbTicketLinkKind = Literal["used", "created_from"]


def _clean_short_list(values: list[str], *, max_item_len: int = 50) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        item = raw.strip()
        if not item:
            continue
        if len(item) > max_item_len:
            raise ValueError(f"Item '{item[:20]}...' exceeds {max_item_len} characters")
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(item)
    return cleaned


class KbCategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    sort_order: int = Field(0, ge=0, le=10000)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Category name cannot be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _strip_desc(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class KbCategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    sort_order: Optional[int] = Field(None, ge=0, le=10000)
    archived: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Category name cannot be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _strip_desc(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class KbCategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    description: Optional[str] = None
    sort_order: int
    archived: bool
    created_at: datetime
    updated_at: datetime


class KbArticleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, max_length=255)
    summary: Optional[str] = Field(None, max_length=500)
    body: Optional[str] = Field(None, max_length=100000)
    category_id: Optional[uuid.UUID] = None
    audience: KbAudience = "internal"
    tags: list[str] = Field(default_factory=list, max_length=20)
    ticket_categories: list[str] = Field(default_factory=list, max_length=20)
    sop_code: Optional[str] = Field(None, max_length=100)
    owner_user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    review_by: Optional[date] = None
    from_ticket_id: Optional[uuid.UUID] = None

    @field_validator("tags", "ticket_categories")
    @classmethod
    def _clean_lists(cls, value: list[str]) -> list[str]:
        return _clean_short_list(value)

    @field_validator("sop_code", "summary")
    @classmethod
    def _strip_opt(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class KbArticleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(..., ge=1)
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    summary: Optional[str] = Field(None, max_length=500)
    body: Optional[str] = Field(None, max_length=100000)
    category_id: Optional[uuid.UUID] = None
    audience: Optional[KbAudience] = None
    tags: Optional[list[str]] = Field(None, max_length=20)
    ticket_categories: Optional[list[str]] = Field(None, max_length=20)
    sop_code: Optional[str] = Field(None, max_length=100)
    owner_user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    review_by: Optional[date] = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Article title cannot be blank")
        return cleaned

    @field_validator("tags", "ticket_categories")
    @classmethod
    def _clean_lists(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return None
        return _clean_short_list(value)

    @field_validator("sop_code", "summary")
    @classmethod
    def _strip_opt(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class KbArticleFeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    helpful: bool
    comment: Optional[str] = Field(None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _strip_comment(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class KbArticleFeedbackResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    helpful: bool
    comment: Optional[str] = None
    created_at: datetime


class KbArticleRevisionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    article_id: uuid.UUID
    revision_no: int
    title: str
    summary: Optional[str] = None
    body: str
    edited_by: uuid.UUID
    created_at: datetime


class KbArticleSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    number: str
    title: str
    summary: Optional[str] = None
    category_id: Optional[uuid.UUID] = None
    category_name: Optional[str] = None
    audience: str
    status: str
    tags: list[str] = Field(default_factory=list)
    ticket_categories: list[str] = Field(default_factory=list)
    sop_code: Optional[str] = None
    owner_user_id: uuid.UUID
    unit_id: Optional[uuid.UUID] = None
    review_by: Optional[date] = None
    published_at: Optional[datetime] = None
    published_by: Optional[uuid.UUID] = None
    helpful_yes: int = 0
    helpful_no: int = 0
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    version: int


class KbArticleResponse(KbArticleSummaryResponse):
    body: str
    linked_ticket_count: int = 0
    my_feedback: Optional[KbArticleFeedbackResponse] = None


class KbSuggestionResponse(BaseModel):
    id: uuid.UUID
    number: str
    title: str
    summary: Optional[str] = None
    audience: str
    category_id: Optional[uuid.UUID] = None
    category_name: Optional[str] = None
    helpful_yes: int = 0
    helpful_no: int = 0
    reason: str
    matched_words: list[str] = Field(default_factory=list)
