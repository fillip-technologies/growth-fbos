"""
Money's copy of the CRM's customers (Money plan P2-c; `models/customer.py`).

- `upsert` takes the CRM's billing view of a customer (what `POST /internal/customers` receives and
  what `GET /api/revenue/v1/internal/clients/{id}/billing` answers). An older version never
  overwrites a newer one, so events that arrive out of order are harmless.
- `fresh` reads the customer from the CRM and saves it: used when a document is drafted, issued
  or paid, so the address and GSTIN printed are the current ones.
- `get` answers the copy, fetching it from the CRM only when it is missing.
"""
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ClientAddressRequiredError, ClientNotFoundError
from models.client_tax_profile import ClientTaxProfile
from models.collection import CollectionCase
from models.customer import Customer
from models.invoice import Invoice
from models.payment import Payment
from models.receivables import TdsReceivable
from models.recurring import Subscription
from services import revenue_client
from services.tax_service import parse_address

FIELDS = ("code", "name", "legal_name", "client_type", "country", "state_code", "pan", "gstin", "status", "billing_address")


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)


async def upsert(session: AsyncSession, organization_id: uuid.UUID, body: dict) -> Customer:
    """Save the CRM's view of a customer; a copy taken from a newer version is kept as it is."""
    customer_id = uuid.UUID(str(body["id"]))
    version = int(body.get("version") or 0)
    customer = await session.get(Customer, customer_id)
    if customer is not None and customer.organization_id != organization_id:
        raise ClientNotFoundError(str(customer_id))
    if customer is not None and customer.source_version > version:
        return customer
    if customer is None:
        customer = Customer(id=customer_id, organization_id=organization_id)
        session.add(customer)
    for field in FIELDS:
        if field in body:
            setattr(customer, field, _text(body[field]))
    if "owner_user_id" in body:
        customer.owner_user_id = uuid.UUID(str(body["owner_user_id"])) if body["owner_user_id"] else None
    customer.code = customer.code or str(customer_id)
    customer.name = customer.name or customer.code
    customer.client_type = customer.client_type or "company"
    customer.country = (customer.country or "IN")[:2]
    customer.status = customer.status or "active"
    customer.source_version = version
    customer.synced_at = datetime.now(timezone.utc)
    await session.flush()
    return customer


async def versions(session: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """Every copied customer's id -> source_version for one organization (used by sync_customers.py)."""
    rows = await session.execute(
        select(Customer.id, Customer.source_version).where(Customer.organization_id == organization_id)
    )
    return {str(cid): int(ver or 0) for cid, ver in rows.all()}


async def remove(session: AsyncSession, organization_id: uuid.UUID, customer_id: uuid.UUID) -> None:
    """The CRM deleted the customer: its copy goes (billing records of it were removed first)."""
    customer = await session.get(Customer, customer_id)
    if customer is not None and customer.organization_id == organization_id:
        profile = await session.get(ClientTaxProfile, customer_id)
        if profile is not None:
            await session.delete(profile)
        await session.delete(customer)
        await session.flush()


async def record_counts(session: AsyncSession, organization_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """The customer's billing records, which keep the CRM from deleting it (kept for tax and accounts)."""
    async def count(model) -> int:
        return int(await session.scalar(
            select(func.count()).select_from(model).where(model.organization_id == organization_id, model.client_id == customer_id)
        ) or 0)

    subscriptions_count = int(await session.scalar(
        select(func.count()).select_from(Subscription).where(
            Subscription.organization_id == organization_id, Subscription.customer_id == customer_id
        )
    ) or 0)
    return {
        "invoices": await count(Invoice),
        "payments": await count(Payment),
        "collection_cases": await count(CollectionCase),
        "tds_receivables": await count(TdsReceivable),
        "subscriptions": subscriptions_count,
    }


async def fresh(session: AsyncSession, organization_id: uuid.UUID, customer_id: uuid.UUID) -> Customer:
    """The customer as the CRM has it now, saved to the copy. Without a CRM client, the copy."""
    revenue = revenue_client.current()
    if revenue is None:
        return await _copy(session, organization_id, customer_id)
    body = await revenue.customer(organization_id, customer_id)
    if body is None:
        raise ClientNotFoundError(str(customer_id))
    return await upsert(session, organization_id, body)


async def get(session: AsyncSession, organization_id: uuid.UUID, customer_id: uuid.UUID) -> Customer:
    """The copy; fetched from the CRM when Money does not have it yet."""
    customer = await session.get(Customer, customer_id)
    if customer is not None and customer.organization_id == organization_id:
        return customer
    if customer is not None:
        raise ClientNotFoundError(str(customer_id))
    return await fresh(session, organization_id, customer_id)


async def _copy(session: AsyncSession, organization_id: uuid.UUID, customer_id: uuid.UUID) -> Customer:
    customer = await session.get(Customer, customer_id)
    if customer is None or customer.organization_id != organization_id:
        raise ClientNotFoundError(str(customer_id))
    return customer


def has_billing_address(client: Customer) -> bool:
    """Whether a billing address is kept: structured, or free text as some older customers' are."""
    raw = client.billing_address
    if parse_address(raw):
        return True
    return isinstance(raw, str) and raw.strip() not in ("", "{}", "null")


def require_billing_address(client: Customer, action: str) -> None:
    """An invoice issued needs the customer's billing address (a prospect may have none yet)."""
    if not has_billing_address(client):
        raise ClientAddressRequiredError(client.id, client.name, action)
