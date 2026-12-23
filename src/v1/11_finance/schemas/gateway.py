"""Schemas for per-company payment gateway settings (Money plan phase 7, step 7.1)."""
from datetime import datetime
from typing import Optional
import uuid

from pydantic import BaseModel, Field


class OnlinePaymentsStatus(BaseModel):
    enabled: bool


class RazorpaySettingsResponse(BaseModel):
    enabled: bool = False
    key_id: Optional[str] = None
    has_key_secret: bool = False
    has_webhook_secret: bool = False
    company_key: Optional[str] = None
    webhook_path: Optional[str] = None
    last_tested_at: Optional[datetime] = None
    last_test_status: Optional[str] = None
    last_test_error: Optional[str] = None
    version: int = 0


class RazorpaySettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    key_id: Optional[str] = Field(None, max_length=120)
    # Omitted / None keeps the stored secret. Empty string clears it.
    key_secret: Optional[str] = Field(None, max_length=255)
    webhook_secret: Optional[str] = Field(None, max_length=255)


class RazorpayTestResponse(BaseModel):
    ok: bool
    status: str
    message: str
    tested_at: datetime


class WebhookEventResponse(BaseModel):
    id: uuid.UUID
    provider_event_id: str
    event_type: Optional[str] = None
    status: str
    amount: Optional[str] = None
    currency: Optional[str] = None
    payment_id: Optional[str] = None
    invoice_no: Optional[str] = None
    attempts: int = 0
    last_error: Optional[str] = None
    next_attempt_at: Optional[datetime] = None
    received_at: datetime
    processed_at: Optional[datetime] = None


class WebhookEventListResponse(BaseModel):
    data: list[WebhookEventResponse]
    failed_count: int
