import uuid
from datetime import date, datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.common import Money
from schemas.customer_email import CustomerEmailSent
from schemas.opportunity import ClientRef


BillingPeriod = Literal["month", "quarter", "year"]
BillTiming = Literal["advance", "arrears"]


class PaymentTermInput(BaseModel):
    seq: int
    # "recurring": `amount` every calendar period for as long as the contract runs (it may have no
    # end date); the next period's line is made ahead.
    trigger_type: Literal["advance", "milestone", "date", "monthly", "on_completion", "recurring"]
    milestone_code: Optional[str] = None
    percent: Optional[float] = Field(None, ge=0, le=100)
    amount: Optional[Money] = None
    due_offset_days: int = 15
    # Recurring terms only (defaults: month, advance, prorate).
    billing_period: Optional[BillingPeriod] = None
    bill_timing: Optional[BillTiming] = None
    prorate: Optional[bool] = None
    # Set by the contract for a recurring term it makes for a quotation line (the line it bills).
    quotation_line_no: Optional[int] = Field(None, ge=1)

    @model_validator(mode="after")
    def _recurring_terms(self) -> "PaymentTermInput":
        if self.trigger_type == "recurring":
            if self.amount is None or self.percent is not None:
                raise ValueError("A recurring term needs its fee per period as an amount, not a percentage")
            self.billing_period = self.billing_period or "month"
            self.bill_timing = self.bill_timing or "advance"
            self.prorate = True if self.prorate is None else self.prorate
        elif self.billing_period or self.bill_timing or self.prorate is not None:
            raise ValueError("Only a recurring term has a billing period, timing or proration")
        return self


class PaymentTermResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    trigger_type: str
    milestone_code: Optional[str] = None
    percent: Optional[float] = None
    amount: Optional[Money] = None
    due_offset_days: int = 15
    billing_period: Optional[BillingPeriod] = None
    bill_timing: Optional[BillTiming] = None
    prorate: Optional[bool] = None
    # A recurring term made for a quotation line: the line it bills.
    quotation_line_no: Optional[int] = None


class ContractCreate(BaseModel):
    quotation_id: uuid.UUID
    contract_type: Literal["project", "retainer", "time_and_material", "amc"] = "project"
    start_date: date
    end_date: Optional[date] = None
    # How the one-time value is billed (percentages total 100). Each recurring quotation line gets
    # its own recurring term from the line's terms unless recurring terms are given here; with
    # only recurring lines no other term is needed.
    payment_terms: List[PaymentTermInput] = Field(default_factory=list)
    sla_tier: Optional[str] = None


class ContractResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    contract_no: str
    contract_type: str
    client: ClientRef
    deal_id: Optional[uuid.UUID] = None
    accepted_quotation_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None
    status: Literal["draft", "pending_signature", "active", "completed", "terminated", "expired"]
    start_date: date
    end_date: Optional[date] = None
    total_value: Money
    payment_terms: List[PaymentTermResponse]
    signed_at: Optional[datetime] = None
    signed_document_id: Optional[uuid.UUID] = None
    version: int
    # What its offerings are delivered as ("project", "service"): the next steps once active.
    fulfilment: List[Literal["project", "service"]] = []


class SignedDocumentSet(BaseModel):
    """The documents-service id of the signed copy, already uploaded to this contract."""

    model_config = ConfigDict(extra="forbid")

    document_id: uuid.UUID


class ContractEmailSent(CustomerEmailSent):
    contract: ContractResponse
