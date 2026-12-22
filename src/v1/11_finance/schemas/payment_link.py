"""Schemas for invoice payment links (Money plan phase 7, step 7.4)."""
from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, field_serializer

PaymentLinkStatus = Literal["active", "paid", "cancelled", "expired"]


class PaymentLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    provider: str
    provider_link_id: str
    short_url: str
    amount: Decimal
    currency: str
    status: PaymentLinkStatus
    reference_id: Optional[str] = None
    created_at: datetime
    cancelled_at: Optional[datetime] = None
    cancel_reason: Optional[str] = None

    @field_serializer("amount")
    def _ser_amount(self, value: Decimal) -> str:
        return f"{value:.2f}"
