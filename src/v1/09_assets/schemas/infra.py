from datetime import date, datetime
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


InfraResourceType = Literal["domain", "ssl_certificate", "hosting", "server", "dns", "cloud_service"]
InfraEnvironment = Literal["production", "staging", "development", "internal"]
InfraStatus = Literal["active", "expiring_soon", "expired", "decommissioned"]

TicketCategory = Literal["hardware", "software", "network", "access", "infra", "other"]
TicketPriority = Literal["low", "medium", "high", "critical"]
TicketStatus = Literal["open", "in_progress", "waiting_on_requester", "resolved", "closed"]


class InfraResourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    resource_type: InfraResourceType
    environment: InfraEnvironment = "production"
    provider_name: Optional[str] = Field(None, max_length=255)
    vendor_account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    hostname_or_domain: Optional[str] = Field(None, max_length=255)
    ip_address: Optional[str] = Field(None, max_length=64)
    region: Optional[str] = Field(None, max_length=100)
    registrar_or_issuer: Optional[str] = Field(None, max_length=255)
    owner_user_id: Optional[uuid.UUID] = None
    owner_unit_id: Optional[uuid.UUID] = None
    expires_at: Optional[date] = None
    auto_renew: bool = False
    renewal_notice_days: int = Field(30, ge=1, le=365)
    notes: Optional[str] = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)


class InfraResourceUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    environment: Optional[InfraEnvironment] = None
    provider_name: Optional[str] = Field(None, max_length=255)
    vendor_account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    hostname_or_domain: Optional[str] = Field(None, max_length=255)
    ip_address: Optional[str] = Field(None, max_length=64)
    region: Optional[str] = Field(None, max_length=100)
    registrar_or_issuer: Optional[str] = Field(None, max_length=255)
    owner_user_id: Optional[uuid.UUID] = None
    owner_unit_id: Optional[uuid.UUID] = None
    expires_at: Optional[date] = None
    auto_renew: Optional[bool] = None
    renewal_notice_days: Optional[int] = Field(None, ge=1, le=365)
    status: Optional[InfraStatus] = None
    notes: Optional[str] = None
    metadata_json: Optional[dict[str, Any]] = None


class InfraResourceRenew(BaseModel):
    expires_at: date
    auto_renew: Optional[bool] = None
    notes: Optional[str] = None


class InfraResourceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    resource_type: str
    environment: str
    provider_name: Optional[str] = None
    vendor_account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    hostname_or_domain: Optional[str] = None
    ip_address: Optional[str] = None
    region: Optional[str] = None
    registrar_or_issuer: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    owner_unit_id: Optional[uuid.UUID] = None
    expires_at: Optional[date] = None
    auto_renew: bool
    renewal_notice_days: int
    status: str
    days_until_expiry: Optional[int] = None
    notes: Optional[str] = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class InfraExpiryAlertResponse(BaseModel):
    source: Literal["infra", "asset"]
    id: uuid.UUID
    code: str
    name: str
    resource_type: str
    expires_at: date
    days_remaining: int
    severity: Literal["expired", "critical", "warning"]
    auto_renew: bool


class ItTicketCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    category: TicketCategory = "hardware"
    priority: TicketPriority = "medium"
    asset_id: Optional[uuid.UUID] = None
    infra_resource_id: Optional[uuid.UUID] = None


class ItTicketUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    category: Optional[TicketCategory] = None
    priority: Optional[TicketPriority] = None
    status: Optional[Literal["open", "in_progress", "waiting_on_requester"]] = None
    assignee_user_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    infra_resource_id: Optional[uuid.UUID] = None


class ItTicketAssign(BaseModel):
    assignee_user_id: uuid.UUID


class ItTicketResolve(BaseModel):
    resolution_notes: str = Field(..., min_length=1, max_length=2000)


class ItTicketResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_no: str
    title: str
    description: Optional[str] = None
    category: str
    priority: str
    status: str
    requester_user_id: uuid.UUID
    assignee_user_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    infra_resource_id: Optional[uuid.UUID] = None
    resolution_notes: Optional[str] = None
    resolved_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class InfraSummaryResponse(BaseModel):
    resources_total: int
    by_type: dict[str, int]
    active: int
    expiring_soon: int
    expired: int
    decommissioned: int
    tickets_total: int
    tickets_open: int
    tickets_in_progress: int
    tickets_resolved: int
    tickets_closed: int
    tickets_critical_open: int
