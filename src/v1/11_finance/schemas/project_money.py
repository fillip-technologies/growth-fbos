"""What came in and what the books and history hold for projects (data import plan, D). Internal."""
from typing import Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


class ProjectAskedIn(BaseModel):
    work_unit_id: uuid.UUID
    contract_id: Optional[uuid.UUID] = Field(None, description="The project's contract: its billing already holds what settled the contract's invoices")
    members: list[uuid.UUID] = Field(
        default_factory=list, max_length=2000,
        description="The project's workstreams at every depth: their payments and costs are counted under this project, each once",
    )


class ProjectMoneyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    projects: list[ProjectAskedIn] = Field(default_factory=list, max_length=200)
    include_costs: bool = Field(False, description="Leave the costs out (null) unless the caller may see expenses")
    client_id: Optional[uuid.UUID] = Field(None, description="Also total this customer's payments that belong to no project")


class ProjectCostsOut(BaseModel):
    books: str = Field(..., description="Charged to the project in the books, INR, before GST")
    history: dict[str, str] = Field(default_factory=dict, description="Approved expenses kept as history only, by currency")
    outside_books_currencies: list[str] = Field(
        default_factory=list, description="Currencies of approved expenses the books could not take (named, never added)"
    )


class ProjectMoneyOut(BaseModel):
    work_unit_id: uuid.UUID
    received: dict[str, str] = Field(default_factory=dict, description="By currency, GST included, TDS counted, net of refunds")
    received_beyond_contract: dict[str, str] = Field(
        default_factory=dict, description="With a contract: what was received for the project that contract billing does not hold"
    )
    costs: Optional[ProjectCostsOut] = None


class UnassignedPaymentsOut(BaseModel):
    count: int
    amounts: dict[str, str]


class ProjectMoneyResponse(BaseModel):
    data: list[ProjectMoneyOut]
    unassigned_payments: Optional[UnassignedPaymentsOut] = None
