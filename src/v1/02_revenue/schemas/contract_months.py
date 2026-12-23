"""What a contract billed, month by month (B5). Amounts in the contract's currency."""

from typing import Optional
import uuid

from pydantic import BaseModel, Field


class ContractMonth(BaseModel):
    month: str = Field(..., description="YYYY-MM: the service period billed, else the month issued")
    fees_billed: float = Field(0.0, description="Issued fees before tax, less credit notes")
    spend_rebilled: float = Field(0.0, description="Ad spend we paid, billed back, before tax")
    drafted: float = Field(0.0, description="Invoices still drafts or waiting for approval, before tax")
    invoiced: float = Field(0.0, description="Issued invoices and debit notes with tax")
    paid: float = Field(0.0, description="What was settled of them (payments and TDS)")
    balance_due: float = 0.0
    invoice_ids: list[uuid.UUID] = Field(default_factory=list)


class ContractMonthsResponse(BaseModel):
    contract_id: uuid.UUID
    client_id: uuid.UUID
    currency: str
    # The projects made from the contract; null when they can't be looked up right now.
    project_ids: Optional[list[uuid.UUID]] = None
    months: list[ContractMonth] = Field(default_factory=list)


class ContractTotals(BaseModel):
    """A contract's billing over its whole life: the month figures added up (project money view, data import plan D)."""

    contract_id: uuid.UUID
    currency: str
    fees_billed: float = Field(0.0, description="Issued fees before tax, less credit notes")
    spend_rebilled: float = Field(0.0, description="Ad spend we paid, billed back, before tax")
    gst: float = Field(0.0, description="Tax on the fees and ad spend billed, less tax on credit notes")
    drafted: float = Field(0.0, description="Still drafts or waiting for approval, before tax (not in income)")
    invoiced: float = Field(0.0, description="Issued invoices and debit notes with tax")
    paid: float = Field(0.0, description="Settled of them, payments and TDS")
    balance_due: float = 0.0


class ContractTotalsResponse(BaseModel):
    data: list[ContractTotals] = Field(default_factory=list)
