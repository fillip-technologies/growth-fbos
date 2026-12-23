"""Tax returns prepared from the books and documents."""
from datetime import datetime
from decimal import Decimal
from typing import Optional
import uuid

from pydantic import BaseModel, Field


class Gstr1Section(BaseModel):
    key: str
    label: str
    count: int
    taxable_value: Decimal
    igst: Decimal
    cgst: Decimal
    sgst: Decimal
    cess: Decimal


class Gstr1Summary(BaseModel):
    gstin: str
    period: str
    sections: list[Gstr1Section]
    # What to check before filing (missing HSN codes, missing exchange rates, gaps in numbering).
    warnings: list[str]


class Gstr3bRow(BaseModel):
    key: str
    label: str
    taxable_value: Optional[Decimal] = None
    igst: Decimal
    cgst: Decimal
    sgst: Decimal
    cess: Decimal


class GstAmounts(BaseModel):
    igst: Decimal
    cgst: Decimal
    sgst: Decimal
    cess: Decimal


class GstCreditUse(BaseModel):
    paid_from: str  # igst | cgst | sgst | cess
    towards: str
    amount: Decimal


class GstSetoffResponse(BaseModel):
    id: uuid.UUID
    gstin: str
    period: str
    liability: GstAmounts
    reverse_charge: GstAmounts
    opening_credit: GstAmounts
    month_credit: GstAmounts
    used: list[GstCreditUse]
    cash: GstAmounts
    carried_forward: GstAmounts
    # Due in cash, reverse charge included: what the `gst` statutory payment clears.
    cash_payable: Decimal
    created_at: datetime
    warnings: list[str] = []


class Gstr3bSummary(BaseModel):
    gstin: str
    period: str
    rows: list[Gstr3bRow]
    warnings: list[str]
    setoff: Optional[GstSetoffResponse] = None


class OpeningCredit(BaseModel):
    """Credit already in the electronic credit ledger before the first set-off made here."""

    igst: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)
    cgst: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)
    sgst: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)
    # Cess credit is not tracked yet: anything above zero is refused, not silently dropped.
    cess: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)


class GstSetoffCreate(BaseModel):
    gstin: str
    period: str = Field(..., description="YYYY-MM")
    opening_credit: Optional[OpeningCredit] = None
