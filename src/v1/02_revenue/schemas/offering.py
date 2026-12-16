import uuid
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from schemas.amc import AmcPricing, AmcStartRule
from schemas.common import Money
from schemas.opportunity import VerticalRef

Fulfilment = Literal["project", "service", "none"]
AmcRequirement = Literal["none", "optional", "required"]
# The kind of business an offering is, for revenue by product line.
ProductLine = Literal["hardware", "software", "services", "amc", "training", "other"]
Unit = Literal["project", "hour", "month", "unit"]
BillingModel = Literal["one_time", "recurring", "milestone", "time_and_material"]
# Selling terms of an ongoing (recurring) offering.
BillingPeriod = Literal["month", "quarter", "year"]
BillTiming = Literal["advance", "arrears"]
FeeType = Literal["fixed", "percent_of_spend", "spend_rebill"]
MAX_INCLUSIONS = 30


class Inclusion(BaseModel):
    """One thing a period of the offering includes ("12 Instagram posts")."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    label: str = Field(..., min_length=1, max_length=120)
    quantity: Optional[int] = Field(None, ge=1, le=10000)
    # The key of the repeating task in the offering's project template that delivers it: then each
    # month counts it done against the quantity. Without one it is only printed.
    task_key: Optional[str] = Field(None, pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")


class SellingTerms(BaseModel):
    """Defaults for quotations and contracts that sell a recurring offering; they copy them."""

    billing_period: Optional[BillingPeriod] = None
    bill_timing: Optional[BillTiming] = None
    prorate_first_period: Optional[bool] = None
    minimum_term_periods: Optional[int] = Field(None, ge=1, le=120)
    notice_days: Optional[int] = Field(None, ge=0, le=365)
    fee_percent: Optional[float] = Field(None, gt=0, le=100)
    minimum_fee: Optional[Money] = None
    inclusions: Optional[list[Inclusion]] = Field(None, max_length=MAX_INCLUSIONS)


class OfferingCreate(SellingTerms):
    code: str = Field(..., min_length=1, max_length=100, description="SKU / Unique offering code")
    name: str = Field(..., min_length=1, max_length=255, description="Display name of service")
    vertical_id: uuid.UUID
    sac_code: Optional[str] = Field(None, max_length=20, description="Services Accounting Code for GST")
    # Optional: only a default for quotation lines. A line can choose its own; with neither, the
    # line takes the company's default category from the billing settings.
    tax_category_code: Optional[str] = Field(None, max_length=100, description="Default tax category for quotation lines")
    gst_rate: Optional[float] = Field(None, ge=0, le=100, description="Legacy: a GST percentage, used when no tax category is given")
    unit: Unit = "project"
    billing_model: BillingModel = "one_time"
    list_price: Money
    default_work_template_code: Optional[str] = None
    fulfilment: Fulfilment = "none"
    product_line: Optional[ProductLine] = None
    fee_type: FeeType = "fixed"


class OfferingAmcOptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: uuid.UUID
    is_default: bool = False


class OfferingAmcOptionsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement: AmcRequirement
    options: list[OfferingAmcOptionInput] = Field(default_factory=list)


class OfferingAmcOptionResponse(BaseModel):
    plan_id: uuid.UUID
    code: str
    name: str
    is_default: bool
    term_months: int
    pricing: AmcPricing
    start_rule: AmcStartRule


class OfferingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    vertical: Optional[VerticalRef] = None
    sac_code: Optional[str] = None
    tax_category_code: Optional[str] = None
    # The category's rate today (or the legacy percentage); None when neither is set.
    gst_rate: Optional[float] = None
    unit: Literal["project", "hour", "month", "unit"]
    billing_model: str
    list_price: Money
    default_work_template_code: Optional[str] = None
    fulfilment: Fulfilment = "none"
    product_line: Optional[ProductLine] = None
    amc_requirement: AmcRequirement = "none"
    amc_options: list[OfferingAmcOptionResponse] = Field(default_factory=list)
    status: Literal["active", "retired"]
    billing_period: Optional[BillingPeriod] = None
    bill_timing: Optional[BillTiming] = None
    prorate_first_period: Optional[bool] = None
    minimum_term_periods: Optional[int] = None
    notice_days: Optional[int] = None
    fee_type: FeeType = "fixed"
    fee_percent: Optional[float] = None
    minimum_fee: Optional[Money] = None
    inclusions: list[Inclusion] = Field(default_factory=list)


class OfferingUpdate(SellingTerms):
    """PATCH /offerings/{id}. A change applies to new quotations only: quotations and contracts
    already made keep what they copied. An explicit null clears an optional field."""

    model_config = ConfigDict(extra="forbid")

    fulfilment: Optional[Fulfilment] = None
    # An explicit null clears it.
    product_line: Optional[ProductLine] = None
    # The default tax category for quotation lines; an explicit null clears it (and any legacy rate).
    tax_category_code: Optional[str] = Field(None, max_length=100)
    # An explicit null clears it.
    sac_code: Optional[str] = Field(None, max_length=20)
    unit: Optional[Unit] = None
    billing_model: Optional[BillingModel] = None
    list_price: Optional[Money] = None
    default_work_template_code: Optional[str] = Field(None, max_length=100)
    fee_type: Optional[FeeType] = None
