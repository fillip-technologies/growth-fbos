import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class WebhookSubscriptionCreate(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    event_types: list[str] = Field(..., min_length=1)
    description: Optional[str] = Field(None, max_length=255)


class WebhookSubscriptionUpdate(BaseModel):
    url: Optional[str] = Field(None, min_length=1, max_length=2048)
    event_types: Optional[list[str]] = Field(None, min_length=1)
    description: Optional[str] = Field(None, max_length=255)
    status: Optional[Literal["active", "paused"]] = None


class WebhookSubscriptionResponse(BaseModel):
    id: uuid.UUID
    url: str
    event_types: list[str]
    description: Optional[str] = None
    secret: str
    status: str
    created_at: datetime


class WebhookTestResponse(BaseModel):
    delivery_id: uuid.UUID
    delivered: bool
    status_code: Optional[int] = None
    error: Optional[str] = None
    sent_at: datetime


class JobResponse(BaseModel):
    id: uuid.UUID
    status: str
    status_url: str
    created_at: datetime
