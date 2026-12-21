"""
Money keeps a copy of each customer for billing (Money plan phase 2, P2-c). Every save or delete of
a client, whatever the path (the form, an import, a lead's conversion, the admin delete), queues an
outbox row in the same transaction; the outbox relay sends it to Money's `/internal/customers`.
Money also fetches a customer it lacks, and fetches it fresh when an invoice is drafted or issued,
so a late row never puts an old address on an invoice. A row carries the client's `version`, and
Money never lets an older version overwrite a newer copy.
"""
import json
from typing import Any
import uuid

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from models.client import Client
from models.outbox import Outbox

SYNC_EVENT = "finance.customer.sync.v1"
DELETE_EVENT = "finance.customer.delete.v1"
EVENTS = (SYNC_EVENT, DELETE_EVENT)
# What Money keeps of a client; a change to anything else is not sent.
BILLING_FIELDS = (
    "code", "name", "legal_name", "client_type", "country", "state_code", "pan", "gstin", "status",
    "billing_address", "owner_user_id", "version",
)


def billing_view(client: Client) -> dict[str, Any]:
    """The client as Money's customer copy has it (`schemas/internal_billing.CustomerSync` there)."""
    address = client.billing_address
    if address is not None and not isinstance(address, str):
        address = json.dumps(address)
    return {
        "organization_id": str(client.organization_id),
        "id": str(client.id),
        "code": client.code,
        "name": client.name,
        "legal_name": client.legal_name,
        "client_type": client.client_type,
        "country": client.country or "IN",
        "state_code": client.state_code,
        "pan": client.pan,
        "gstin": client.gstin,
        "status": client.status,
        "billing_address": address,
        "owner_user_id": str(client.owner_user_id) if client.owner_user_id else None,
        "version": client.version or 0,
    }


def _billing_changed(client: Client) -> bool:
    state = inspect(client)
    return any(state.attrs[name].history.has_changes() for name in BILLING_FIELDS)


def _queue(session: Session, client: Client, event_type: str) -> None:
    payload = billing_view(client) if event_type == SYNC_EVENT else {
        "organization_id": str(client.organization_id), "id": str(client.id),
    }
    session.add(Outbox(
        organization_id=client.organization_id, event_type=event_type, aggregate_type="revenue.client",
        aggregate_id=client.id, payload=payload,
    ))


def _queue_customer_changes(session: Session, flush_context: Any, instances: Any) -> None:
    for client in [obj for obj in session.new if isinstance(obj, Client)]:
        if client.id is None:
            client.id = uuid.uuid4()
        _queue(session, client, SYNC_EVENT)
    for client in [obj for obj in session.dirty if isinstance(obj, Client)]:
        if _billing_changed(client):
            _queue(session, client, SYNC_EVENT)
    for client in [obj for obj in session.deleted if isinstance(obj, Client)]:
        _queue(session, client, DELETE_EVENT)


def register() -> None:
    """Queue Money's customer copies on every session's flush (once; main.py calls it at import)."""
    if not event.contains(Session, "before_flush", _queue_customer_changes):
        event.listen(Session, "before_flush", _queue_customer_changes)
