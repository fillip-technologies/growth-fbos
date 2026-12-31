"""Pydantic schemas for vendors (Money plan step 4.2)."""
from datetime import datetime
from decimal import Decimal
import re
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.common import MoneyOut

VendorStatus = Literal["active", "inactive"]
DeducteeType = Literal["individual", "company", "huf", "firm", "llp", "aop", "boi", "trust", "government", "other"]


def _upper_or_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _strip_or_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _clean_account_number(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = re.sub(r"[\s-]+", "", value)
    if not cleaned:
        return None
    if not re.fullmatch(r"[0-9]{9,18}", cleaned):
        raise ValueError("Account number must be 9 to 18 digits")
    return cleaned


class VendorCreate(BaseModel):
    code: Optional[str] = Field(None, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    vendor_type: str = Field("supplier", max_length=50)
    gstin: Optional[str] = Field(None, max_length=20)
    state_code: Optional[str] = Field(None, max_length=2)
    pan: Optional[str] = Field(None, max_length=20)
    has_pan: bool = True
    default_tds_section: Optional[str] = Field(None, max_length=30)
    deductee_type: Optional[DeducteeType] = None
    is_msme: bool = False
    udyam_no: Optional[str] = Field(None, max_length=40)
    payment_terms_days: Optional[int] = Field(None, ge=0, le=365)
    contact_name: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    address: Optional[str] = None
    website: Optional[str] = Field(None, max_length=512)
    ifsc: Optional[str] = Field(None, max_length=20)
    bank_name: Optional[str] = Field(None, max_length=255)
    account_holder_name: Optional[str] = Field(None, max_length=255)
    account_number: Optional[str] = None
    account_last4: Optional[str] = Field(None, pattern=r"^\d{4}$")
    notes: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name cannot be empty")
        return cleaned

    @field_validator("gstin", "pan", "ifsc", "state_code", "udyam_no", mode="before")
    @classmethod
    def _upper_fields(cls, v):
        return _upper_or_none(v) if isinstance(v, str) else v

    @field_validator(
        "code", "default_tds_section", "contact_name", "email", "phone", "address", "website",
        "bank_name", "account_holder_name", "notes", mode="before",
    )
    @classmethod
    def _trim_fields(cls, v):
        return _strip_or_none(v) if isinstance(v, str) else v

    @field_validator("account_number", mode="before")
    @classmethod
    def _validate_account_number(cls, v):
        return _clean_account_number(v) if isinstance(v, str) else v


class VendorUpdate(BaseModel):
    code: Optional[str] = Field(None, max_length=100)
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    vendor_type: Optional[str] = Field(None, max_length=50)
    gstin: Optional[str] = Field(None, max_length=20)
    state_code: Optional[str] = Field(None, max_length=2)
    pan: Optional[str] = Field(None, max_length=20)
    has_pan: Optional[bool] = None
    default_tds_section: Optional[str] = Field(None, max_length=30)
    deductee_type: Optional[DeducteeType] = None
    is_msme: Optional[bool] = None
    udyam_no: Optional[str] = Field(None, max_length=40)
    payment_terms_days: Optional[int] = Field(None, ge=0, le=365)
    contact_name: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    address: Optional[str] = None
    website: Optional[str] = Field(None, max_length=512)
    ifsc: Optional[str] = Field(None, max_length=20)
    bank_name: Optional[str] = Field(None, max_length=255)
    account_holder_name: Optional[str] = Field(None, max_length=255)
    account_number: Optional[str] = None
    account_last4: Optional[str] = Field(None, pattern=r"^\d{4}$")
    notes: Optional[str] = None
    status: Optional[VendorStatus] = None

    @field_validator("gstin", "pan", "ifsc", "state_code", "udyam_no", mode="before")
    @classmethod
    def _upper_fields(cls, v):
        return _upper_or_none(v) if isinstance(v, str) else v

    @field_validator(
        "code", "name", "default_tds_section", "contact_name", "email", "phone", "address", "website",
        "bank_name", "account_holder_name", "notes", mode="before",
    )
    @classmethod
    def _trim_fields(cls, v):
        return _strip_or_none(v) if isinstance(v, str) else v

    @field_validator("account_number", mode="before")
    @classmethod
    def _validate_account_number(cls, v):
        return _clean_account_number(v) if isinstance(v, str) else v


class VendorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    code: str
    name: str
    vendor_type: str
    gstin: Optional[str] = None
    state_code: Optional[str] = None
    pan: Optional[str] = None
    has_pan: bool
    default_tds_section: Optional[str] = None
    deductee_type: Optional[str] = None
    is_msme: bool
    udyam_no: Optional[str] = None
    payment_terms_days: Optional[int] = None
    contact_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    website: Optional[str] = None
    ifsc: Optional[str] = None
    bank_name: Optional[str] = None
    account_holder_name: Optional[str] = None
    account_last4: Optional[str] = None
    has_account_number: bool = False
    notes: Optional[str] = None
    status: str
    version: int
    created_at: datetime
    updated_at: datetime
    balance_owed: MoneyOut = Decimal("0.00")
    advance_balance: MoneyOut = Decimal("0.00")


class VendorAccountNumberResponse(BaseModel):
    account_number: str
