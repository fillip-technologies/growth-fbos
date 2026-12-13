import uuid
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from schemas.common import Money
from schemas.opportunity import VerticalRef

Fulfilment = Literal["project", "service", "none"]
# The kind of business an offering is, for revenue by product line.
ProductLine = Literal["hardware", "software", "services", "amc", "training", "other"]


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
