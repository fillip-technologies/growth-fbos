"""A company's own provider keys for Prospecting: what it may read back is only whether one is saved and its last 4."""

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

KeyProvider = Literal["apollo", "opencorporates", "companies_house"]
KEY_PROVIDERS = ("apollo", "opencorporates", "companies_house")


class KeyResponse(BaseModel):
    provider: KeyProvider
    # A key is saved and can be used.
    configured: bool = False
    # The last 4 characters of the saved key, to recognise it by. The key itself is never returned.
    last4: Optional[str] = None
    # Apollo credits or OpenCorporates calls a month (India time); 0 allows none. Null for companies_house.
    monthly_limit: Optional[int] = None
    # A key is saved but can no longer be read (the server's encryption key changed): enter it again.
    needs_reentry: bool = False
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


class KeyUpdate(BaseModel):
    """Leave `key` out to keep the saved one (only the limit changes)."""

    model_config = ConfigDict(extra="forbid")

    # Up to 500 visible ASCII characters, no spaces. Checked in the service so that a refusal never repeats it.
    key: Optional[str] = Field(None, description="The provider's key; omit to keep the saved one")
    monthly_limit: Optional[int] = Field(None, ge=0, le=100_000_000)


class KeyCheckResult(BaseModel):
    # ok: the provider accepted the key. refused: it did not. rate_limited: try again later. unavailable: could not ask.
    status: Literal["ok", "refused", "rate_limited", "unavailable"]
