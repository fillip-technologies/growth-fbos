"""The fixed-asset register, depreciation and disposal."""
from datetime import date
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"


class _Terms(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    account_id: Optional[uuid.UUID] = Field(None, description="A fixed-asset account; 'Fixed assets' when not given")
    salvage_value: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)
    method: Literal["slm", "wdv"]
    rate_percent: Optional[Decimal] = Field(None, gt=0, le=100, max_digits=5, decimal_places=2, description="Per year")
    life_months: Optional[int] = Field(None, ge=1, le=1200, description="Straight line only")
    org_unit_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = Field(None, description="The record in Assets, if there is one")


class FixedAssetCreate(_Terms):
    cost: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2)
    put_to_use_on: date
    opening_depreciation: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2)
    opening_month: Optional[str] = Field(None, pattern=MONTH, description="The last month the opening figure covers")


class FixedAssetFromBill(_Terms):
    """Cost and date come from the bill line; the date can be later, when the thing was put to use."""

    bill_line_id: uuid.UUID
    put_to_use_on: Optional[date] = None


class FixedAssetUpdate(BaseModel):
    """Terms can change only while nothing has been depreciated; the name and links always."""

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    org_unit_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    salvage_value: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=2)
    method: Optional[Literal["slm", "wdv"]] = None
    rate_percent: Optional[Decimal] = Field(None, gt=0, le=100, max_digits=5, decimal_places=2)
    life_months: Optional[int] = Field(None, ge=1, le=1200)


class FixedAssetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    account_id: uuid.UUID
    cost: Decimal
    salvage_value: Decimal
    put_to_use_on: date
    method: str
    rate_percent: Optional[Decimal]
    life_months: Optional[int]
    opening_depreciation: Decimal
    opening_month: Optional[str]
    org_unit_id: Optional[uuid.UUID]
    asset_id: Optional[uuid.UUID]
    bill_line_id: Optional[uuid.UUID]
    status: str
    disposed_on: Optional[date]
    disposal_proceeds: Optional[Decimal]
    accumulated_depreciation: Decimal = Decimal(0)
    book_value: Decimal = Decimal(0)
    depreciated_through: Optional[str] = None


class DepreciationRunCreate(BaseModel):
    month: str = Field(..., pattern=MONTH)


class DepreciationResult(BaseModel):
    month: str
    posted: int
    total: Decimal


class DisposalCreate(BaseModel):
    disposed_on: date
    proceeds: Decimal = Field(Decimal(0), ge=0, max_digits=14, decimal_places=2, description="Without GST")
    money_account_id: Optional[uuid.UUID] = Field(None, description="Where the proceeds went; needed when above zero")
