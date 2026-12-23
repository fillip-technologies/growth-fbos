import base64
import binascii
import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Generic, List, Optional, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, StringConstraints, field_serializer

T = TypeVar("T")

# Money travels as a decimal string with two places ("1250.00"), like every other service.
MoneyOut = Annotated[Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str)]
# Input accepts a number or a numeric string; at most two decimal places.
MoneyIn = Annotated[Decimal, Field(max_digits=14, decimal_places=2)]
Currency = Annotated[str, Field(min_length=3, max_length=3, pattern="^[A-Z]{3}$")]


class PageMeta(BaseModel):
    next_cursor: Optional[str] = Field(None, description="Opaque cursor token for next page")
    has_more: bool = Field(False, description="Whether more records exist")
    limit: int = Field(25, description="Page limit requested")
    # Set only by lists paged by number (`page=`): how many records match, and the page answered.
    total: Optional[int] = Field(None, description="Records matching the filters (numbered paging only)")
    page: Optional[int] = Field(None, description="Page number answered (numbered paging only)")


class PageResponse(BaseModel, Generic[T]):
    data: List[T]
    page: PageMeta


class Period(BaseModel):
    from_date: date
    to_date: date


def encode_cursor(payload: dict[str, Any]) -> str:
    json_bytes = json.dumps(payload, default=str).encode("utf-8")
    return base64.urlsafe_b64encode(json_bytes).decode("ascii")


def decode_cursor(cursor_str: str) -> dict[str, Any]:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor_str.encode("ascii")).decode("utf-8"))
    except (ValueError, binascii.Error):
        return {}
    return decoded if isinstance(decoded, dict) else {}


# --- Billing (moved from the CRM with invoices and payments, Money plan phase 2) ---

def _not_in_future(v: date) -> date:
    if v > date.today():
        raise ValueError("date cannot be in the future")
    return v


# A date that may be back-dated but never set in the future (the optional "*_on" fields).
PastDate = Annotated[date, AfterValidator(_not_in_future)]

# The customer's purchase order / work order number (B4), trimmed; printed on their invoices.
CustomerPoNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
CUSTOMER_PO_FIELDS = frozenset({"customer_po_number", "customer_po_date"})


class Address(BaseModel):
    line1: str = Field(..., description="Street address line 1")
    line2: Optional[str] = Field(None, description="Street address line 2")
    city: str = Field(..., description="City / District")
    state: str = Field(..., description="State name")
    state_code: str = Field(..., description="2-digit GST state code e.g. 10, 27")
    postal_code: str = Field(..., description="PIN / Postal code")
    country: str = Field("IN", description="ISO 3166-1 alpha-2 country code")


class Money(BaseModel):
    """Money amount and ISO 4217 currency; the amount travels as a decimal string with 2 places."""

    amount: float = Field(..., description="Numeric money amount")
    currency: str = Field("INR", description="ISO 4217 3-letter currency code")

    @field_serializer("amount")
    def serialize_amount(self, amount: float) -> str:
        return f"{amount:.2f}"


class ClientRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class UserRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
