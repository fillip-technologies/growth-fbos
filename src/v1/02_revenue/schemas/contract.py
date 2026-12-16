import uuid
from datetime import date, datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from finance.billing.strategies import SPEND_FEES
from schemas.amc import AmcChoice
from schemas.common import CustomerPoNumber, Money
from schemas.customer_email import CustomerEmailSent
from schemas.opportunity import ClientRef


BillingPeriod = Literal["month", "quarter", "year"]
BillTiming = Literal["advance", "arrears"]
# fixed: `amount` per period; spend_rebill: the ad spend we paid in the period; percent_of_spend:
# `fee_percent` of all ad spend in the period, at least `minimum_fee`.
FeeType = Literal["fixed", "percent_of_spend", "spend_rebill"]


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
    # Recurring terms only: what the fee is worked out from (default fixed).
    fee_type: FeeType = "fixed"
    fee_percent: Optional[float] = Field(None, gt=0, le=100)
    minimum_fee: Optional[Money] = None

    @model_validator(mode="after")
    def _recurring_terms(self) -> "PaymentTermInput":
        if self.trigger_type != "recurring":
            if self.billing_period or self.bill_timing or self.prorate is not None:
                raise ValueError("Only a recurring term has a billing period, timing or proration")
            if self.fee_type != "fixed" or self.fee_percent is not None or self.minimum_fee is not None:
                raise ValueError("Only a recurring term can be worked out from ad spend")
            return self
        if self.percent is not None:
            raise ValueError("A recurring term needs its fee per period as an amount, not a percentage")
        if self.fee_type == "fixed" and self.amount is None:
            raise ValueError("A recurring term needs its fee per period as an amount")
        if self.fee_type == "percent_of_spend" and self.fee_percent is None:
            raise ValueError("A fee charged on ad spend needs its percentage (fee_percent)")
        if self.fee_type != "percent_of_spend" and (self.fee_percent is not None or self.minimum_fee is not None):
            raise ValueError("Only a fee charged as a percentage of ad spend has fee_percent or minimum_fee")
        self.billing_period = self.billing_period or "month"
        self.prorate = True if self.prorate is None else self.prorate
        if self.fee_type in SPEND_FEES:
            # A period's spend is known only once it is over.
            self.amount = None
            self.bill_timing = "arrears"
        self.bill_timing = self.bill_timing or "advance"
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
    fee_type: FeeType = "fixed"
    fee_percent: Optional[float] = None
    minimum_fee: Optional[Money] = None
    # A recurring fee changed from a date (B7): the old term ends the day before the new one starts.
    start_date: Optional[date] = None
    end_date: Optional[date] = None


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
    # The customer's purchase order / work order: copied onto every invoice drafted for the contract.
    customer_po_number: Optional[CustomerPoNumber] = None
    customer_po_date: Optional[date] = None
    amcs: List[AmcChoice] = Field(default_factory=list)


ContractStatus = Literal["draft", "pending_signature", "active", "completed", "terminated", "expired", "cancelled"]
CONTRACT_STATUSES: tuple[str, ...] = ContractStatus.__args__


class ContractUpdate(BaseModel):
    """A correction made before anything is invoiced. Only the fields sent change; `payment_terms`
    replaces all the terms, checked as on create (recurring quotation lines get their own term
    unless recurring terms are given). `end_date: null` makes the contract open-ended. The
    customer's PO fields alone may also change once invoices exist (`null` clears them); invoices
    already drafted keep theirs."""

    model_config = ConfigDict(extra="forbid")

    start_date: Optional[date] = None
    end_date: Optional[date] = None
    payment_terms: Optional[List[PaymentTermInput]] = None
    sla_tier: Optional[str] = Field(None, max_length=50)
    customer_po_number: Optional[CustomerPoNumber] = None
    customer_po_date: Optional[date] = None
    amcs: List[AmcChoice] = Field(default_factory=list)

    @model_validator(mode="after")
    def _something_to_change(self) -> "ContractUpdate":
        if not self.model_fields_set:
            raise ValueError(
                "Send at least one of start_date, end_date, payment_terms, sla_tier, customer_po_number or customer_po_date"
            )
        if "start_date" in self.model_fields_set and self.start_date is None:
            raise ValueError("A contract always has a start date")
        if "payment_terms" in self.model_fields_set and self.payment_terms is None:
            raise ValueError("Send the payment terms as a list")
        return self


class ContractCancel(BaseModel):
    """Why a contract made by mistake is cancelled (shown on the contract as `end_reason`)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(..., min_length=1, max_length=1000)


class ContractInclusion(BaseModel):
    """What one period of a recurring line includes ("12 Instagram posts"), from the quotation's copy
    of the offering's terms. `task_key` names the project template's repeating task that delivers
    it: each month counts that task done against `quantity`."""

    quotation_line_no: int
    label: str
    quantity: Optional[int] = None
    task_key: Optional[str] = None


class ContractAmcSummary(BaseModel):
    id: uuid.UUID
    amc_no: str
    plan_name: str
    status: str
    start_date: date
    end_date: date
    price: Money
    amc_contract_id: uuid.UUID
    amc_contract_no: str
    quotation_line_no: Optional[int] = None


class ContractAmcOf(BaseModel):
    amc_id: uuid.UUID
    amc_no: str
    sale_contract_id: Optional[uuid.UUID] = None


class ContractResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    contract_no: str
    contract_type: str
    client: ClientRef
    deal_id: Optional[uuid.UUID] = None
    accepted_quotation_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None
    status: ContractStatus
    start_date: date
    end_date: Optional[date] = None
    total_value: Money
    payment_terms: List[PaymentTermResponse]
    signed_at: Optional[datetime] = None
    signed_document_id: Optional[uuid.UUID] = None
    version: int
    # "End retainer" (B7): when notice was given and why; end_date is when it ends. A cancelled
    # contract keeps the reason it was cancelled in end_reason.
    notice_given_on: Optional[date] = None
    end_reason: Optional[str] = None
    customer_po_number: Optional[str] = None
    customer_po_date: Optional[date] = None
    # What each period of its recurring lines includes (only on a single contract's read).
    inclusions: List[ContractInclusion] = []
    # What its offerings are delivered as ("project", "service"): the next steps once active.
    fulfilment: List[Literal["project", "service"]] = []
    amcs: List[ContractAmcSummary] = Field(default_factory=list)
    amc_of: Optional[ContractAmcOf] = None


class SignedDocumentSet(BaseModel):
    """The documents-service id of the signed copy, already uploaded to this contract."""

    model_config = ConfigDict(extra="forbid")

    document_id: uuid.UUID


class ContractEmailSent(CustomerEmailSent):
    contract: ContractResponse
