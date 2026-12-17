import uuid
from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from schemas.common import Address, PastDate
from schemas.opportunity import UserRef


class ContactCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    designation: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    is_primary: bool = False


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    designation: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    is_primary: bool = False


class ClientCreate(BaseModel):
    """Create a customer record (`clients` table, C2)."""

    name: str = Field(..., min_length=1, max_length=255, description="Customer display / trade name")
    legal_name: str = Field(..., min_length=1, max_length=512, description="Registered business legal name")
    client_type: Literal["company", "individual", "government"] = "company"
    gstin: Optional[str] = Field(None, description="15-character GST identification number")
    pan: Optional[str] = Field(None, description="10-character Permanent Account Number")
    billing_address: Address
    owner_user_id: uuid.UUID
    source: Optional[str] = None
    market_segment_id: Optional[uuid.UUID] = None
    # Back-dating support: when omitted, the customer record is dated today.
    created_on: Optional[PastDate] = None


class ProspectCreate(ClientCreate):
    """A customer met through a lead: the billing address may come later, before the first
    quotation is sent or invoice issued (CLIENT_ADDRESS_REQUIRED)."""

    billing_address: Optional[Address] = None


class ClientUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    legal_name: Optional[str] = Field(None, min_length=1, max_length=512)
    gstin: Optional[str] = None
    billing_address: Optional[Address] = None
    owner_user_id: Optional[uuid.UUID] = None
    status: Optional[Literal["prospect", "active", "inactive"]] = None
    is_key_account: Optional[bool] = None
    account_manager_user_id: Optional[uuid.UUID] = None
    market_segment_id: Optional[uuid.UUID] = None


class ClientResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    legal_name: Optional[str] = None
    client_type: str
    pan: Optional[str] = None
    gstin: Optional[str] = None
    state_code: Optional[str] = None
    billing_address: Optional[Address] = None
    owner: UserRef
    is_key_account: bool = False
    account_manager_user_id: Optional[uuid.UUID] = None
    market_segment_id: Optional[uuid.UUID] = None
    market_segment_name: Optional[str] = None
    status: str
    source: Optional[str] = None
    attributes: dict = Field(default_factory=dict)
    version: int
    created_at: datetime
    contacts: List[ContactResponse] = []


class ClientMatch(BaseModel):
    """A customer that may be the same business as one about to be created, and why."""

    id: uuid.UUID
    code: str
    name: str
    status: str
    gstin: Optional[str] = None
    reasons: List[Literal["gstin", "pan", "email", "name"]]


CustomerCreate = ClientCreate
ProspectCustomerCreate = ProspectCreate
CustomerUpdate = ClientUpdate
CustomerResponse = ClientResponse
CustomerMatch = ClientMatch
