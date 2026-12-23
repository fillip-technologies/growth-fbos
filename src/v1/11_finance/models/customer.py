"""
Customers as billing sees them: a copy of the CRM's customer record (Money plan P2-c).

The CRM (revenue) owns customers. Money keeps the fields invoices, payments, tax and statements
need, so lists can join and search them and billing keeps working while the CRM is down. The id
is the CRM's client id. Revenue sends every save and delete (`POST /internal/customers`,
`DELETE /internal/customers/{id}`); `services/customers.py` also fetches a customer that is
missing or about to be billed. The column names are the CRM's, so billing code reads them as before.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    legal_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    client_type: Mapped[str] = mapped_column(String(50), nullable=False, default="company")
    # ISO-2 country and GST state code of the billing address, kept in step by the CRM.
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="IN")
    state_code: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    pan: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active")
    # The account owner in the CRM: who collection cases of the customer are assigned to.
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # The CRM's billing address as stored there (JSON text of an address).
    billing_address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Money's own, not the CRM's (so never in `customers.FIELDS`): no payment reminders (step 7.8).
    reminders_opted_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The CRM record's version this copy was taken from: an older save never overwrites a newer one.
    source_version: Mapped[int] = mapped_column(nullable=False, default=0)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


# Billing code moved from the CRM names the customer `Client`.
Client = Customer
