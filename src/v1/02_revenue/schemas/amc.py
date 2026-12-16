from datetime import date, datetime
from typing import Any, List, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import Money
from schemas.opportunity import ClientRef


class AmcSettingItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str = Field(..., description="Stable key matching ^[a-z0-9][a-z0-9_]{0,49}$")
    label: str = Field(..., description="Display label")
    unit: Optional[str] = Field(None, description="Entitlement unit (visit, call, hour, amount, report, item)")
    counted_by: Optional[str] = Field(None, description="Entitlement source (tickets, visits, manual)")
    active: bool = Field(True, description="Whether this option can be chosen for new plans")
    sort: int = Field(0, description="Display order")


class AmcSettingsResponse(BaseModel):
    coverage_types: List[AmcSettingItem]
    entitlement_kinds: List[AmcSettingItem]
    exclusions: List[AmcSettingItem]


class AmcSettingsListUpdate(BaseModel):
    items: List[AmcSettingItem]


class AmcStartRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["with_sale", "after_months"] = "with_sale"
    months: Optional[int] = Field(None, ge=1, le=60)


class AmcPricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["flat", "per_item", "percent_of_line"]
    amount: Optional[Money] = None
    percent: Optional[float] = None


class AmcServiceLevel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: Literal["critical", "high", "medium", "low"]
    response_hours: int = Field(..., ge=1, le=720)
    resolution_hours: int = Field(..., ge=1, le=2160)
    on_site: bool = True


class AmcEntitlement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., min_length=1, max_length=50)
    quantity: Optional[int] = Field(None, ge=1, le=10000)
    per: Literal["term", "period"] = "term"
    overage_price: Optional[Money] = None


class AmcRenewalRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reminder_days: int = Field(30, ge=0, le=180)
    uplift_percent: float = Field(0, ge=0, le=100)
    make_quotation: bool = True


class AmcPlanTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    coverage_type: str = Field(..., min_length=1, max_length=50)
    term_months: int = Field(12, ge=1, le=60)
    start_rule: AmcStartRule = Field(default_factory=AmcStartRule)
    billing_period: Literal["month", "quarter", "year"] = "year"
    bill_timing: Literal["advance", "arrears"] = "advance"
    covers: Literal["devices", "sites", "software", "other"] = "devices"
    pricing: AmcPricing
    service_hours: Literal["business_hours", "extended", "24x7"] = "business_hours"
    service_levels: List[AmcServiceLevel] = Field(default_factory=list)
    entitlements: List[AmcEntitlement] = Field(default_factory=list)
    exclusions: List[str] = Field(default_factory=list)
    extra_exclusions: List[str] = Field(default_factory=list, max_length=30)
    renewal: AmcRenewalRule = Field(default_factory=AmcRenewalRule)
    notes: Optional[str] = Field(None, max_length=5000)


class AmcBilledAsOffering(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    tax_category_code: Optional[str] = None
    sac_code: Optional[str] = None


class AmcPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=160)
    billed_as_offering_id: uuid.UUID
    terms: Any
    attributes: Optional[dict[str, Any]] = None


class AmcPlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=160)
    billed_as_offering_id: uuid.UUID
    terms: Any
    attributes: Optional[dict[str, Any]] = None


class AmcPlanStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "retired"]


class AmcPlanVersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version_no: int
    created_at: datetime
    created_by: Optional[uuid.UUID] = None


class AmcPlanVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version_no: int
    terms: AmcPlanTerms
    created_at: datetime


class AmcPlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    status: Literal["active", "retired"]
    billed_as: AmcBilledAsOffering
    current_version: int
    terms: AmcPlanTerms
    attributes: Optional[dict[str, Any]] = None
    version: int
    used_by_offerings: int = 0
    active_amcs: int = 0


class AmcPlanDetailResponse(AmcPlanResponse):
    versions: List[AmcPlanVersionSummary] = Field(default_factory=list)


class QuotationAmcOptionResponse(BaseModel):
    plan_id: uuid.UUID
    code: str
    name: str
    is_default: bool
    price: Money
    start_date: date
    end_date: date
    term_months: int
    billing_period: Literal["month", "quarter", "year"]
    summary: str


class QuotationAmcChoiceLineResponse(BaseModel):
    quotation_line_no: int
    offering_id: uuid.UUID
    offering_name: str
    description: Optional[str] = None
    quantity: float
    line_value: Money
    requirement: Literal["optional", "required"]
    options: List[QuotationAmcOptionResponse] = Field(default_factory=list)


class QuotationAmcChoicesResponse(BaseModel):
    lines: List[QuotationAmcChoiceLineResponse] = Field(default_factory=list)


class AmcChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quotation_line_no: int = Field(..., ge=1)
    plan_id: Optional[uuid.UUID] = None
    declined: bool = False
    start_date: Optional[date] = None
    price: Optional[Money] = None
    decline_reason: Optional[str] = Field(None, max_length=1000)


class AmcAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quotation_line_no: int = Field(..., ge=1)
    plan_id: uuid.UUID
    start_date: Optional[date] = None
    price: Optional[Money] = None


class AmcPlanRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str


AmcStatus = Literal["pending_signature", "scheduled", "active", "expiring", "expired", "renewed", "cancelled"]


class AmcSummary(BaseModel):
    id: uuid.UUID
    amc_no: str
    client: ClientRef
    plan: AmcPlanRef
    status: AmcStatus
    start_date: date
    end_date: date
    price: Money
    currency: str
    amc_contract_id: uuid.UUID
    amc_contract_no: str
    sale_contract_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None
    covered_items: int = 0
    usage_warning: bool = False


class AmcResponse(AmcSummary):
    terms: AmcPlanTerms
    plan_version_no: int
    quotation_line_no: Optional[int] = None
    sale_contract_no: Optional[str] = None
    previous_amc_id: Optional[uuid.UUID] = None
    renewed_by_amc_id: Optional[uuid.UUID] = None
    renewal_opportunity_id: Optional[uuid.UUID] = None
    renewal_quotation_id: Optional[uuid.UUID] = None
    renewal_quotation_no: Optional[str] = None
    attributes: Optional[dict[str, Any]] = None
    version: int


class AmcRenewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: Optional[uuid.UUID] = None
    start_date: Optional[date] = None
    price: Optional[Money] = None


class AmcUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_user_id: Optional[uuid.UUID] = None
    attributes: Optional[dict[str, Any]] = None
    start_date: Optional[date] = None
    price: Optional[Money] = None


AmcCoveredItemKind = Literal["device", "site", "item"]


class AmcCoveredItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: AmcCoveredItemKind = "item"
    inventory_device_id: Optional[uuid.UUID] = None
    name: str = Field(..., min_length=1, max_length=160)
    serial_no: Optional[str] = Field(None, max_length=120)
    model: Optional[str] = Field(None, max_length=160)
    location: Optional[str] = Field(None, max_length=255)


class AmcCoveredItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Optional[AmcCoveredItemKind] = None
    inventory_device_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(None, min_length=1, max_length=160)
    serial_no: Optional[str] = Field(None, max_length=120)
    model: Optional[str] = Field(None, max_length=160)
    location: Optional[str] = Field(None, max_length=255)


class AmcCoveredItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    amc_id: uuid.UUID
    kind: AmcCoveredItemKind
    inventory_device_id: Optional[uuid.UUID] = None
    name: str
    serial_no: Optional[str] = None
    model: Optional[str] = None
    location: Optional[str] = None
    added_on: date
    removed_on: Optional[date] = None


class AmcDeclineOfferingRef(BaseModel):
    id: uuid.UUID
    name: str


class AmcDeclineResponse(BaseModel):
    id: uuid.UUID
    client: ClientRef
    sale_contract_id: Optional[uuid.UUID] = None
    sale_contract_no: Optional[str] = None
    quotation_line_no: int
    offering: AmcDeclineOfferingRef
    declined_on: date
    reason: Optional[str] = None
    converted_amc_id: Optional[uuid.UUID] = None


class AmcEntitlementUsage(BaseModel):
    kind: str
    label: str
    unit: Optional[str] = None
    quantity: Optional[int] = None
    per: Literal["term", "period"]
    used: float
    left: Optional[float] = None
    period_start: date
    period_end: date
    overage_price: Optional[Money] = None
    over_limit: bool


class AmcUsageEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    amc_id: uuid.UUID
    kind: str
    quantity: float
    source: Literal["ticket", "visit", "manual"]
    source_id: Optional[uuid.UUID] = None
    used_on: date
    period_start: date
    billable: bool
    billing_line_id: Optional[uuid.UUID] = None
    note: Optional[str] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


class AmcUsageResponse(BaseModel):
    entitlements: List[AmcEntitlementUsage] = Field(default_factory=list)
    entries: List[AmcUsageEntryResponse] = Field(default_factory=list)


class AmcUsageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., min_length=1, max_length=50)
    quantity: float = Field(1, gt=0, le=100000)
    source: Literal["manual", "visit"] = "manual"
    source_id: Optional[uuid.UUID] = None
    used_on: date = Field(default_factory=date.today)
    note: Optional[str] = Field(None, max_length=2000)


class InternalAmcUsageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    kind: str = Field(..., min_length=1, max_length=50)
    quantity: float = Field(1, gt=0, le=100000)
    source: Literal["ticket", "visit", "manual"]
    source_id: Optional[uuid.UUID] = None
    used_on: date = Field(default_factory=date.today)
    note: Optional[str] = Field(None, max_length=2000)


class AmcCoverageResponse(BaseModel):
    amc_no: Optional[str] = None
    client_id: Optional[uuid.UUID] = None
    kind: Optional[str] = None
    covered: bool
    over_limit: bool = False
    billable_price: Optional[Money] = None
    reason: Optional[Literal["not_active", "not_included", "over_limit"]] = None
    service_level: Optional[AmcServiceLevel] = None
