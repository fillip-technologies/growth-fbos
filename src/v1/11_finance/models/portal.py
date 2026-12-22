"""Customer portal links (Money plan phase 7, step 7.6, decision P7-h).

A random token per customer opens a public page with that customer's issued invoices, statement,
PDFs and Pay. The token is looked up by its SHA-256 hash. An encrypted copy (FIELD_ENCRYPTION_KEY)
lets staff copy the link again and lets invoice emails (step 7.7) include it. No expiry; revoking
ends it. At most one link per customer is active: making a new one revokes the old one.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CustomerPortalLink(Base):
    __tablename__ = "customer_portal_links"
    __table_args__ = (
        Index("ix_customer_portal_links_org_customer", "organization_id", "customer_id"),
        # One active link per customer, held by the database (P7R.14): the customer id while active,
        # NULL once revoked (unique indexes allow many NULLs on MariaDB and SQLite).
        UniqueConstraint("organization_id", "active_customer_id", name="uq_customer_portal_links_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    active_customer_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # First characters of the token, so staff can tell links apart without the whole token.
    token_preview: Mapped[str] = mapped_column(String(8), nullable=False)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    last_opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    open_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
