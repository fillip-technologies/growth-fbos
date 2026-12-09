"""IT Infrastructure resources (domains, SSL, hosting, servers) and internal IT help-desk tickets (M11)."""

import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InfraResource(Base):
    __tablename__ = "it_infra_resources"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_it_infra_resources_org_code"),
        Index("ix_it_infra_resources_org_type", "organization_id", "resource_type"),
        Index("ix_it_infra_resources_org_expires", "organization_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType(36), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType(36), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(50), nullable=False)
    environment: Mapped[str] = mapped_column(String(50), nullable=False, default="production")
    provider_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    vendor_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(36), ForeignKey("vendor_accounts.id", ondelete="SET NULL"), nullable=True
    )
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(36), ForeignKey("assets.id", ondelete="SET NULL"), nullable=True
    )
    hostname_or_domain: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    region: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    registrar_or_issuer: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(36), nullable=True)
    owner_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(36), nullable=True)
    expires_at: Mapped[Optional[date]] = mapped_column(Date(), nullable=True)
    auto_renew: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    renewal_notice_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


class ItHelpdeskTicket(Base):
    __tablename__ = "it_helpdesk_tickets"
    __table_args__ = (
        UniqueConstraint("organization_id", "ticket_no", name="uq_it_helpdesk_tickets_org_no"),
        Index("ix_it_helpdesk_tickets_org_status", "organization_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType(36), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType(36), nullable=False, index=True)
    ticket_no: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(50), nullable=False, default="hardware")
    priority: Mapped[str] = mapped_column(String(50), nullable=False, default="medium")
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="open")
    requester_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType(36), nullable=False, index=True)
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(36), nullable=True, index=True)
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(36), ForeignKey("assets.id", ondelete="SET NULL"), nullable=True
    )
    infra_resource_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(36), ForeignKey("it_infra_resources.id", ondelete="SET NULL"), nullable=True
    )
    resolution_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)
