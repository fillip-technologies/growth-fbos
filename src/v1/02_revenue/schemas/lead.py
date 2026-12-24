import uuid
from datetime import date, datetime
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.activity import ActivityTaskChoice, ActivityTaskRef
from schemas.client import ClientResponse, ProspectCreate
from schemas.common import Consent, Money, PastDate
from schemas.opportunity import OpportunityDetailResponse, UserRef, VerticalRef


class CampaignRef(BaseModel):
    id: uuid.UUID
    campaign_no: str
    name: str
    platform: Optional[str] = None


LeadSource = Literal["website", "referral", "campaign", "walk_in", "partner", "other"]


class LeadCreate(BaseModel):
    # The business line (vertical): optional, a tag for reports (C1.1).
    vertical_id: Optional[uuid.UUID] = None
    source: LeadSource = "website"
    contact_name: str = Field(..., min_length=1, max_length=255)
    contact_email: Optional[str] = Field(None, max_length=255)
    contact_phone: Optional[str] = Field(None, max_length=50)
    company_name: Optional[str] = Field(None, max_length=255)
    campaign_ref: Optional[str] = None
    campaign_id: Optional[uuid.UUID] = None
    owner_user_id: Optional[uuid.UUID] = None
    market_segment_id: Optional[uuid.UUID] = None
    consent: Consent
    attributes: Optional[dict] = None
    # Back-dating support: when omitted, the lead is dated today.
    created_on: Optional[PastDate] = None


# The lead's own details: corrected only until it is qualified, each change written to its history.
LEAD_DETAIL_FIELDS = ("contact_name", "contact_email", "contact_phone", "company_name", "vertical_id", "source")


class LeadUpdate(BaseModel):
    """
    The lead's details. Its status and who handles it change only through their own actions
    (claim, transfer, calls, qualify, disqualify, reopen), each written to its history.
    The contact, company, business line and source (`LEAD_DETAIL_FIELDS`) can be corrected
    until the lead is qualified; `null` clears an optional one, a blank text counts as `null`.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    score: Optional[int] = Field(None, ge=0, le=100)
    campaign_id: Optional[uuid.UUID] = None
    attributes: Optional[dict] = None
    # Not null: every lead has a contact name and a source.
    contact_name: Optional[str] = Field(None, min_length=1, max_length=255)
    contact_email: Optional[str] = Field(None, max_length=255)
    contact_phone: Optional[str] = Field(None, max_length=50)
    company_name: Optional[str] = Field(None, max_length=255)
    vertical_id: Optional[uuid.UUID] = None
    market_segment_id: Optional[uuid.UUID] = None
    source: Optional[LeadSource] = None

    @model_validator(mode="after")
    def _required_details_not_cleared(self) -> "LeadUpdate":
        cleared = [name for name in ("contact_name", "source") if name in self.model_fields_set and getattr(self, name) is None]
        if cleared:
            raise ValueError(f"{', '.join(cleared)} can't be empty")
        return self


class LeadTransfer(BaseModel):
    """Hand the lead to someone else, or with no `to_user_id` back to the unclaimed leads."""

    to_user_id: Optional[uuid.UUID] = None
    reason: str = Field(..., min_length=1, max_length=1000)


class LeadBulkAssign(BaseModel):
    """
    Give several unclaimed open leads to one person who may take leads. All of them are assigned
    or, when any can't be (closed, already taken, not found), none.
    """

    model_config = ConfigDict(extra="forbid")

    lead_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=100)
    to_user_id: uuid.UUID
    reason: Optional[str] = Field(None, max_length=1000)


# The call's task and the task it finished or made: the same as any activity's.
LeadCallTask = ActivityTaskChoice
LeadCallTaskRef = ActivityTaskRef


class LeadCallCreate(BaseModel):
    """A call with the lead. The first one moves a new lead to contacted."""

    occurred_at: Optional[datetime] = None
    summary: str = Field(..., min_length=1, max_length=10000, description="What was discussed")
    requirements: Optional[str] = Field(None, max_length=10000)
    expectations: Optional[str] = Field(None, max_length=10000, description="The customer's interests and expectations")
    next_action: Optional[str] = Field(None, max_length=2000)
    follow_up_on: Optional[date] = None
    task: ActivityTaskChoice = Field(default_factory=ActivityTaskChoice)


class LeadDisqualify(BaseModel):
    reason: Literal["no_budget", "no_need", "unreachable", "duplicate", "competitor", "other"]
    note: Optional[str] = None


class OpportunityInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    # Optional: a rough figure if known; the proposal and quotation fill it in later.
    expected_value: Optional[Money] = None
    expected_close_date: date


class LeadQualifyRequest(BaseModel):
    """Who the customer is (an existing one, or a new prospect) and the opportunity to work."""

    existing_client_id: Optional[uuid.UUID] = None
    # A new prospect, with or without its billing address yet.
    new_client: Optional[ProspectCreate] = None
    opportunity: OpportunityInput


class LeadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    deal_id: Optional[uuid.UUID] = None
    vertical: Optional[VerticalRef] = None
    market_segment_id: Optional[uuid.UUID] = None
    market_segment_name: Optional[str] = None
    status: str
    source: Optional[str] = None
    campaign_ref: Optional[str] = None
    campaign_id: Optional[uuid.UUID] = None
    campaign: Optional[CampaignRef] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    company_name: Optional[str] = None
    # "Sales outreach by"; None while the lead waits to be claimed.
    owner: Optional[UserRef] = None
    score: Optional[int] = None
    client_id: Optional[uuid.UUID] = None
    attributes: dict = Field(default_factory=dict)
    next_follow_up_on: Optional[date] = None
    converted_at: Optional[datetime] = None
    converted_by_user_id: Optional[uuid.UUID] = None
    version: int
    created_at: datetime
    # The lead's id in the system it was imported from; None for leads made here.
    external_ref: Optional[str] = None


LeadEventType = Literal[
    "created",
    "claimed",
    "transferred",
    "released",
    "contacted",
    "qualified",
    "disqualified",
    "reopened",
    "converted",
    "details_changed",
    "enriched",
]


class LeadDetailChange(BaseModel):
    """One corrected detail: its value before and after."""

    # `from` is a Python keyword, so the field is named `from_` and sent as "from".
    model_config = ConfigDict(populate_by_name=True)

    from_: Optional[str] = Field(None, alias="from")
    to: Optional[str] = None


class LeadEventResponse(BaseModel):
    id: uuid.UUID
    event: LeadEventType
    occurred_at: datetime
    actor_user_id: Optional[uuid.UUID] = None
    from_user_id: Optional[uuid.UUID] = None
    to_user_id: Optional[uuid.UUID] = None
    from_status: Optional[str] = None
    to_status: Optional[str] = None
    note: Optional[str] = None
    # details_changed only: each corrected field (see LEAD_DETAIL_FIELDS) with its old and new value.
    changes: Optional[dict[str, LeadDetailChange]] = None


class LeadPerson(BaseModel):
    """Someone who may take leads."""

    id: uuid.UUID
    name: str


class LeadQualifyResult(BaseModel):
    lead: LeadResponse
    client: ClientResponse
    opportunity: OpportunityDetailResponse
    client_created: bool


class LeadBulkAssignResult(BaseModel):
    """The leads as assigned, in the order asked for."""

    assigned: list[LeadResponse]
