import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class NotificationDefaultsUpdate(BaseModel):
    # Digits only, with or without a leading "+": 91, +91, 1, 971.
    phone_country_code: str = Field(..., min_length=1, max_length=4)

    @field_validator("phone_country_code")
    @classmethod
    def _digits(cls, value: str) -> str:
        code = value.strip().lstrip("+")
        if not code.isdigit() or not 1 <= len(code) <= 3 or code.startswith("0"):
            raise ValueError("A country code is 1 to 3 digits, like 91")
        return code


class NotificationDefaultsResponse(BaseModel):
    phone_country_code: str
    # Whether this server sends email, SMS, WhatsApp and webhooks at all (set per server, not here).
    sending_enabled: bool
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None
