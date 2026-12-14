"""A project's money month by month (retainer plan B5)."""
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

# ok: read; no_access: the caller can't read that part; unavailable: the service didn't answer;
# not_applicable: nothing to read (a project made from no contract has no fees).
SourceStatus = Literal["ok", "no_access", "unavailable", "not_applicable"]


class ProfitSources(BaseModel):
    fees: SourceStatus
    ad_spend: SourceStatus
    cost_entries: SourceStatus
    expenses: SourceStatus


class ProfitFigures(BaseModel):
    fees_billed: Optional[float] = Field(None, description="Fees issued for the month, before tax, less credit notes")
    spend_rebilled: Optional[float] = Field(None, description="Ad spend we paid, billed back to the customer")
    revenue: Optional[float] = Field(None, description="fees_billed + spend_rebilled")
    drafted: Optional[float] = Field(None, description="Invoices for the month still drafts (not in revenue)")
    paid: Optional[float] = Field(None, description="Settled of the month's invoices, with tax")
    balance_due: Optional[float] = None
    cost_entries: Optional[float] = Field(None, description="The project's cost entries dated in the month")
    expenses: Optional[float] = Field(None, description="Approved expenses for the project, before tax")
    ad_spend_paid_by_us: Optional[float] = None
    costs: Optional[float] = Field(None, description="cost_entries + expenses + ad_spend_paid_by_us")
    profit: Optional[float] = Field(None, description="revenue - costs; null unless every part could be read")
    margin_pct: Optional[float] = Field(None, description="profit / revenue x 100; null without revenue")


class ProfitMonth(ProfitFigures):
    month: str = Field(..., description="YYYY-MM")


class ProfitProject(BaseModel):
    id: uuid.UUID
    name: str
    ongoing: bool = False
    contract_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None


class ProjectProfit(BaseModel):
    project: ProfitProject
    currency: str
    from_month: str
    to_month: str
    # The share of the contract's fees counted here: 1, or 1/N when N projects were made from it.
    fee_share: Optional[float] = None
    projects_on_contract: Optional[int] = None
    sources: ProfitSources
    # Currencies other than `currency` that had amounts; those amounts are left out.
    other_currencies: list[str] = Field(default_factory=list)
    months: list[ProfitMonth] = Field(default_factory=list)
    totals: ProfitFigures
