"""Schemas for Marketing / Ads campaigns and daily metrics (W3 / AD-1..AD-5)."""

import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

CampaignPlatform = Literal["google", "meta", "linkedin", "youtube", "other"]
CampaignObjective = Literal["leads", "traffic", "sales", "awareness", "engagement", "app_promotion"]
CampaignFor = Literal["company", "customer"]
CampaignBudgetType = Literal["daily", "monthly", "total"]
CampaignStatus = Literal["draft", "pending_approval", "live", "paused", "ended"]
SpendPaidBy = Literal["client", "agency"]


class CampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_no: Optional[str] = Field(None, min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=255)
    platform: CampaignPlatform
    objective: CampaignObjective = "leads"
    for_whom: CampaignFor = "company"
    client_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    client_service_id: Optional[uuid.UUID] = None
    spend_paid_by: SpendPaidBy = "client"
    ad_account_id: Optional[str] = Field(None, max_length=120)
    budget_type: CampaignBudgetType = "monthly"
    budget_amount: float = Field(0.0, ge=0)
    currency: str = Field("INR", min_length=3, max_length=10)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None
    team_unit_id: Optional[uuid.UUID] = None
    landing_page_url: Optional[str] = Field(None, max_length=1000)
    utm_campaign: Optional[str] = Field(None, max_length=255)
    checklist: list[str] = Field(default_factory=list, max_length=20)
    notes: Optional[str] = Field(None, max_length=10000)

    @model_validator(mode="after")
    def _validate_dates_and_customer(self) -> "CampaignCreate":
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        if self.client_id is not None and self.for_whom == "company":
            self.for_whom = "customer"
        if self.for_whom == "customer" and self.client_id is None:
            raise ValueError("client_id is required when for_whom is 'customer'")
        if self.for_whom == "company":
            self.spend_paid_by = "agency"
        return self


class CampaignUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    platform: Optional[CampaignPlatform] = None
    objective: Optional[CampaignObjective] = None
    for_whom: Optional[CampaignFor] = None
    client_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    client_service_id: Optional[uuid.UUID] = None
    spend_paid_by: Optional[SpendPaidBy] = None
    ad_account_id: Optional[str] = Field(None, max_length=120)
    budget_type: Optional[CampaignBudgetType] = None
    budget_amount: Optional[float] = Field(None, ge=0)
    currency: Optional[str] = Field(None, min_length=3, max_length=10)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    owner_user_id: Optional[uuid.UUID] = None
    team_unit_id: Optional[uuid.UUID] = None
    landing_page_url: Optional[str] = Field(None, max_length=1000)
    utm_campaign: Optional[str] = Field(None, max_length=255)
    checklist: Optional[list[str]] = Field(None, max_length=20)
    notes: Optional[str] = Field(None, max_length=10000)


class CampaignDailyUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric_date: date
    spend: float = Field(..., ge=0)
    impressions: int = Field(0, ge=0)
    clicks: int = Field(0, ge=0)
    leads_reported: int = Field(0, ge=0)
    conversions: int = Field(0, ge=0)


class CampaignDailyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    campaign_id: uuid.UUID
    metric_date: date
    spend: float
    impressions: int
    clicks: int
    leads_reported: int
    conversions: int
    source: str
    created_at: datetime
    updated_at: datetime


class CampaignTotals(BaseModel):
    spend: float = 0.0
    impressions: int = 0
    clicks: int = 0
    leads_reported: int = 0
    conversions: int = 0
    leads: int = 0
    won_leads: int = 0
    revenue: float = 0.0
    cost_per_lead: Optional[float] = None
    roas: Optional[float] = None


class CampaignResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    campaign_no: str
    name: str
    platform: CampaignPlatform
    objective: CampaignObjective
    for_whom: CampaignFor
    client_id: Optional[uuid.UUID] = None
    client_name: Optional[str] = None
    project_id: Optional[uuid.UUID] = None
    client_service_id: Optional[uuid.UUID] = None
    spend_paid_by: SpendPaidBy = "client"
    ad_account_id: Optional[str] = None
    budget_type: CampaignBudgetType
    budget_amount: float
    approved_budget_amount: Optional[float] = None
    currency: str
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    status: CampaignStatus
    owner_user_id: Optional[uuid.UUID] = None
    team_unit_id: Optional[uuid.UUID] = None
    landing_page_url: Optional[str] = None
    utm_campaign: Optional[str] = None
    checklist: list[str] = Field(default_factory=list)
    recurring_rule_ids: list[str] = Field(default_factory=list)
    approval_request_id: Optional[uuid.UUID] = None
    pending_budget_amount: Optional[float] = None
    notes: Optional[str] = None
    version: int
    created_at: datetime
    updated_at: datetime
    totals: CampaignTotals = Field(default_factory=CampaignTotals)


class MonthlySpendCampaign(BaseModel):
    campaign_id: uuid.UUID
    campaign_no: str
    name: str
    platform: CampaignPlatform
    spend_paid_by: SpendPaidBy
    spend: float


class MonthlySpend(BaseModel):
    """Ad spend of one project (or customer, when no project is linked) in one calendar month."""

    month: str = Field(..., description="YYYY-MM")
    period_start: date
    period_end: date
    project_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None
    currency: str
    spend: float
    spend_paid_by_client: float
    spend_paid_by_agency: float
    campaigns: list[MonthlySpendCampaign] = Field(default_factory=list)


class MonthlySpendResponse(BaseModel):
    from_month: str
    to_month: str
    months: list[MonthlySpend] = Field(default_factory=list)


class ProjectLifetimeSpend(BaseModel):
    project_id: uuid.UUID
    spend_paid_by_agency: dict[str, float] = Field(
        default_factory=dict, description="Ad spend we paid over the project's whole life, by currency"
    )


class LifetimeSpendResponse(BaseModel):
    data: list[ProjectLifetimeSpend] = Field(default_factory=list)


class CampaignSummaryResponse(BaseModel):
    campaign_count: int = 0
    live_count: int = 0
    total_spend: float = 0.0
    total_leads: int = 0
    won_leads: int = 0
    total_revenue: float = 0.0
    cost_per_lead: Optional[float] = None
    roas: Optional[float] = None


class CampaignLeadSummary(BaseModel):
    id: uuid.UUID
    code: str
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    company_name: Optional[str] = None
    source: Optional[str] = None
    campaign_ref: Optional[str] = None
    status: str
    owner_user_id: Optional[uuid.UUID] = None
    created_at: datetime


class LegacyLeadMatchSuggestion(BaseModel):
    company_ref: str
    lead_count: int
    sample_lead_ids: list[uuid.UUID] = Field(default_factory=list)
    suggested_campaign_id: Optional[uuid.UUID] = None
    suggested_campaign_no: Optional[str] = None
    suggested_campaign_name: Optional[str] = None
    match_reason: Optional[str] = None


class LegacyLeadMatchMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_ref: str = Field(..., min_length=1, max_length=255)
    campaign_id: uuid.UUID


class LegacyLeadMatchApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mappings: list[LegacyLeadMatchMapping] = Field(..., min_length=1, max_length=200)


class LegacyLeadMatchApplyResponse(BaseModel):
    matched_groups: int
    updated_leads: int


class CampaignSendBack(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=2000)
