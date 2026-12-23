"""A project's money over its whole life, and a customer's projects side by side (data import plan, D).

Which figures include GST, so nobody subtracts one kind from the other:
- `income`, `costs` and `profit` are BEFORE GST.
- `gst` is the GST on the income. `total_with_gst` is `income + gst`.
- `received` and `due` INCLUDE GST (what the customer paid, TDS counted as paid, and what is still owed).
Anything the server could not read is null, never 0, and a null part hides `profit` and `margin_pct`.
"""
from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.project_profit import SourceStatus

IncomeSource = Literal["contract", "agreed_price", "not_set", "main_project"]

# What each money figure is measured with, spelled out for every reader of the answer.
GST_BASIS = {
    "income": "before GST", "gst": "GST on the income", "total_with_gst": "with GST", "received": "with GST, TDS counted as paid",
    "due": "with GST", "costs": "before GST", "profit": "before GST",
}


class MoneyProject(BaseModel):
    id: uuid.UUID
    code: str = ""
    name: str
    status: str = ""
    ongoing: bool = False
    client_id: Optional[uuid.UUID] = None
    contract_id: Optional[uuid.UUID] = None


class MainProject(BaseModel):
    """For a workstream: the project it belongs to, where its income is counted."""

    id: uuid.UUID
    code: str = ""
    name: str = ""


class MoneySources(BaseModel):
    income: SourceStatus = Field(..., description="Contract billing (with a contract) or the project's own price")
    payments: SourceStatus
    expenses: SourceStatus = Field(..., description="Books costs and history-only expenses; no_access without finance.expense.read")
    ad_spend: SourceStatus
    team_cost: SourceStatus
    workstreams: SourceStatus = Field("ok", description="The list of the project's workstreams, whose money is counted with it")


class MoneyProblem(BaseModel):
    part: Literal["income", "received", "due", "expenses", "ad_spend", "team_cost", "profit", "currency", "workstreams"]
    message: str = Field(..., description="Plain words: what is missing and what to do. Never names a pay figure")


class CostFigures(BaseModel):
    books: Optional[float] = Field(None, description="What the books charge to the project, before GST")
    history_expenses: Optional[float] = Field(None, description="Approved expenses kept as history from before the books start date")
    ad_spend: Optional[float] = Field(None, description="Ad spend we paid on its campaigns")
    team: Optional[float] = Field(None, description="Team cost; null when any part of it cannot be worked out")
    total: Optional[float] = Field(None, description="books + history_expenses + ad_spend + team; null unless every part is known")


class TeamLine(BaseModel):
    """One person's line. Only sent to a caller holding people.compensation.read."""

    worker_id: uuid.UUID
    name: str = ""
    code: str = ""
    from_date: date
    to_date: Optional[date] = None
    share_pct: float
    cost: Optional[float] = Field(None, description="Null when it cannot be worked out")
    amount_given: bool = Field(False, description="The cost is the amount typed on the line, not worked out from pay records")


class TeamCost(BaseModel):
    total: Optional[float] = None
    people_count: int = Field(0, description="Different people on the project's cost lines")
    lines_unknown: int = Field(0, description="Lines whose cost could not be worked out")
    # Null for a caller without people.compensation.read: no per-person figure appears anywhere in the answer then.
    people: Optional[list[TeamLine]] = None


class ProjectMoney(BaseModel):
    project: MoneyProject
    currency: str = Field(..., description="The currency of every figure below; others are never added, only named in other_currencies")
    income_source: IncomeSource
    contract_overrides_price: bool = Field(False, description="The project has a contract and an agreed price; only the contract is used")
    income: Optional[float] = Field(None, description="Before GST. Null when not set or not readable")
    gst: Optional[float] = Field(None, description="GST on the income")
    total_with_gst: Optional[float] = None
    received: Optional[float] = Field(None, description="With GST, TDS counted as received, net of refunds")
    due: Optional[float] = Field(None, description="With GST. Negative: paid ahead")
    costs: CostFigures
    profit: Optional[float] = Field(None, description="income - costs.total, both before GST; null unless both are known")
    margin_pct: Optional[float] = None
    fee_share: Optional[float] = Field(None, description="With a contract: the share of its billing counted here, 1 or 1/N")
    projects_on_contract: Optional[int] = None
    sources: MoneySources
    other_currencies: list[str] = Field(default_factory=list, description="Currencies with amounts that were left out")
    problems: list[MoneyProblem] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    main_project: Optional[MainProject] = Field(None, description="Set on a workstream: income and profit are on that project")
    workstream_count: int = Field(0, description="Workstreams (all depths) whose payments and costs are counted in these figures")
    team: TeamCost
    basis: dict[str, str] = Field(default_factory=lambda: dict(GST_BASIS))


class MoneyTotal(BaseModel):
    currency: str
    income: float
    gst: float
    received: float
    due: float
    costs: float
    profit: float
    margin_pct: Optional[float] = None


class LeftOut(BaseModel):
    project_id: uuid.UUID
    code: str = ""
    name: str
    message: str


class UnassignedPayments(BaseModel):
    count: int
    amounts: dict[str, float] = Field(default_factory=dict, description="By currency, with GST and TDS, net of refunds")


class CustomerMoneySources(BaseModel):
    projects: SourceStatus = "ok"
    payments: SourceStatus


class CustomerMoney(BaseModel):
    client_id: uuid.UUID
    projects: list[ProjectMoney] = Field(default_factory=list)
    project_count: int = Field(0, description="Projects shown")
    truncated: bool = Field(False, description="The customer has more than 200 projects; only the newest 200 are shown")
    # Only when every row is fully known and in one currency; otherwise null and `left_out` says why.
    total: Optional[MoneyTotal] = None
    left_out: list[LeftOut] = Field(default_factory=list)
    # The customer's payments that belong to no project; null when they could not be read.
    unassigned_payments: Optional[UnassignedPayments] = None
    sources: CustomerMoneySources
