"""Pydantic schemas for statutory payments (Money plan step 4.9)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.common import MoneyIn, MoneyOut
from schemas.finance import LedgerEntryRef

StatutoryKind = Literal["tds", "pf", "esi", "pt", "gst"]


class StatutoryPaymentCreate(BaseModel):
    kind: StatutoryKind
    tds_section: Optional[str] = Field(None, max_length=30)
    period_month: str = Field(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    challan_no: Optional[str] = Field(None, max_length=60)
    bsr_code: Optional[str] = Field(None, max_length=20)
    payment_date: date
    paid_from_account_id: Optional[uuid.UUID] = None
    amount: MoneyIn = Field(..., gt=0)
    interest: MoneyIn = Field(Decimal("0.00"), ge=0)
    late_fee: MoneyIn = Field(Decimal("0.00"), ge=0)
    notes: Optional[str] = None

    @model_validator(mode="after")
    def _tds_needs_section(self) -> "StatutoryPaymentCreate":
        if self.kind == "tds" and not (self.tds_section and self.tds_section.strip()):
            raise ValueError("tds_section is required for TDS payments")
        return self


class StatutoryPaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    kind: str
    tds_section: Optional[str] = None
    period_month: str
    challan_no: Optional[str] = None
    bsr_code: Optional[str] = None
    payment_date: date
    paid_from_account_id: Optional[uuid.UUID] = None
    amount: MoneyOut
    interest: MoneyOut
    late_fee: MoneyOut
    total_paid: MoneyOut
    notes: Optional[str] = None
    created_by: uuid.UUID
    created_at: datetime
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)
