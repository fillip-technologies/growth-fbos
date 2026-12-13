from datetime import date
import uuid
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import Money
from schemas.opportunity import VerticalRef

Fulfilment = Literal["project", "service", "none"]
# The kind of business an offering is, for revenue by product line.
ProductLine = Literal["hardware", "software", "services", "amc", "training", "other"]
# Who gets a repeating task. Delivery's `manager_of` is refused: an automatic rule has no creator.
RECURRING_ASSIGNEE_TYPES = ("unit_head", "position", "record_owner")


def _check_assignee_rule(raw: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The checks of Delivery's `validate_assignee_rule_dict`, for the types an offering may use."""
    if raw is None:
        return None
    rule = dict(raw)
    rule_type = rule.get("type") or rule.get("kind")
    if rule_type not in RECURRING_ASSIGNEE_TYPES:
        raise ValueError("assignee_rule.type must be unit_head, position or record_owner")
    if rule_type == "unit_head":
        if not rule.get("unit_id"):
            raise ValueError("unit_head assignee_rule requires unit_id")
        rule["unit_id"] = str(uuid.UUID(str(rule["unit_id"])))
    elif rule_type == "position":
        if not rule.get("position_id"):
            raise ValueError("position assignee_rule requires position_id")
        rule["position_id"] = str(uuid.UUID(str(rule["position_id"])))
    return rule


class RecurringWorkItem(BaseModel):
    """One repeating task an offering is delivered as (S-2). Never billed."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$", description="Unique within the offering")
    title: str = Field(..., min_length=1, max_length=255)
    rrule: str = Field(..., min_length=7, max_length=500, description="An RRULE, e.g. FREQ=MONTHLY;BYMONTHDAY=1")
    due_in_days: int = Field(0, ge=0, le=30)
    task_type_code: Optional[str] = Field(None, min_length=1, max_length=100)
    # A checklist template's code (Delivery task templates); its title and checklist are used.
    template_code: Optional[str] = Field(None, min_length=1, max_length=100)
    owning_unit_id: Optional[uuid.UUID] = None
    # None (the team's normal way), {"type": "unit_head", "unit_id"}, {"type": "position",
    # "position_id"} or {"type": "record_owner"} (the project's owner).
    assignee_rule: Optional[dict[str, Any]] = None

    @field_validator("rrule")
    @classmethod
    def _rrule_starts_with_freq(cls, value: str) -> str:
        # Delivery reads the whole rule when it makes it; Revenue only checks the shape.
        if not value.startswith("FREQ="):
            raise ValueError("rrule must start with FREQ=")
        return value

    @field_validator("assignee_rule")
    @classmethod
    def _assignee_rule(cls, value: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return _check_assignee_rule(value)


class RecurringWork(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RecurringWorkItem] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _codes_unique(self) -> "RecurringWork":
        codes = [item.code for item in self.items]
        if len(codes) != len(set(codes)):
            raise ValueError("recurring work item codes must be unique")
        return self


class OfferingCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=100, description="SKU / Unique offering code")
    name: str = Field(..., min_length=1, max_length=255, description="Display name of service")
    vertical_id: uuid.UUID
    sac_code: Optional[str] = Field(None, max_length=20, description="Services Accounting Code for GST")
    # Optional: only a default for quotation lines. A line can choose its own; with neither, the
    # line takes the company's default category from the billing settings.
    tax_category_code: Optional[str] = Field(None, max_length=100, description="Default tax category for quotation lines")
    gst_rate: Optional[float] = Field(None, ge=0, le=100, description="Legacy: a GST percentage, used when no tax category is given")
    unit: Literal["project", "hour", "month", "unit"] = "project"
    billing_model: Literal["one_time", "recurring", "milestone", "time_and_material"] = "one_time"
    list_price: Money
    default_work_template_code: Optional[str] = None
    fulfilment: Fulfilment = "none"
    product_line: Optional[ProductLine] = None
    recurring_work: Optional[RecurringWork] = None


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
    recurring_work: Optional[RecurringWork] = None
    status: Literal["active", "retired"]


class OfferingUpdate(BaseModel):
    """PATCH /offerings/{id}."""

    model_config = ConfigDict(extra="forbid")

    fulfilment: Optional[Fulfilment] = None
    # An explicit null clears it.
    product_line: Optional[ProductLine] = None
    # The default tax category for quotation lines; an explicit null clears it (and any legacy rate).
    tax_category_code: Optional[str] = Field(None, max_length=100)
    # An explicit null clears it.
    sac_code: Optional[str] = Field(None, max_length=20)
    # An explicit null (or no items) clears it; left out, it stays.
    recurring_work: Optional[RecurringWork] = None


class ContractRecurringWorkLine(BaseModel):
    contract_term_id: uuid.UUID
    offering_id: uuid.UUID
    offering_name: str
    items: list[RecurringWorkItem]


class ContractRecurringWorkResponse(BaseModel):
    """GET /internal/contracts/{id}/recurring-work: what Delivery makes recurring rules from."""

    contract_id: uuid.UUID
    status: str
    start_date: date
    end_date: Optional[date] = None
    lines: list[ContractRecurringWorkLine] = Field(default_factory=list)
