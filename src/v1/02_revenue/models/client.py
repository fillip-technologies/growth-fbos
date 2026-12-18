import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, JSON, String, Text, UniqueConstraint, false, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Client(Base):
    """A customer record (`clients` table) belonging to an organization (C2)."""

    __tablename__ = "clients"
    __table_args__ = (UniqueConstraint("organization_id", "external_ref", name="uq_clients_org_external_ref"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    legal_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    client_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Copies of the billing address's country (ISO-2) and GST state code, kept in step on every
    # save, so dashboards can group customers without parsing the address.
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="IN", server_default="IN")
    state_code: Mapped[Optional[str]] = mapped_column(String(2), nullable=True, index=True)
    pan: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active")
    billing_address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    is_key_account: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false(), index=True)
    account_manager_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    market_segment_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("market_segments.id", name="fk_clients_market_segment_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # default= (not just server_default=) so a freshly-constructed, unflushed
    # instance already has a usable created_at for the response returned from
    # the same request that created it.
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(nullable=False, default=0)


class ClientContact(Base):
    """A contact person belonging to a customer (`client_contacts` table, C2)."""

    __tablename__ = "client_contacts"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    designation: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    contact_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


Customer = Client
CustomerContact = ClientContact
