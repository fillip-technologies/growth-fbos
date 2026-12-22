"""Schemas for per-company payment gateway settings (Money plan phase 7, step 7.1)."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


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
