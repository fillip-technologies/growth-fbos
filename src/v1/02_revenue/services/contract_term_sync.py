"""
Mirror Revenue recurring `ContractPaymentTerm` rows into Money's `subscriptions` table (P5-a).

Every save, activation, fee change, end, renewal, or cancellation of a contract with recurring
terms queues outbox rows in the same transaction. The outbox relay delivers them to Money's
`/api/finance/v1/internal/subscriptions/contract-terms`.
"""
from decimal import Decimal
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.outbox import Outbox
from services.customer_sync import billing_view

SYNC_EVENT = "finance.contract_term.sync.v1"
DELETE_EVENT = "finance.contract_term.delete.v1"
EVENTS = (SYNC_EVENT, DELETE_EVENT)

PERIOD_MAP = {
    "month": "month",
    "quarter": "quarter",
    "half_year": "half_year",
    "year": "year",
}


def contract_term_payload(
    contract: Contract,
    client: Client,
    term: ContractPaymentTerm,
    *,
    offering_id: Optional[uuid.UUID] = None,
    name: Optional[str] = None,
    version: Optional[int] = None,
) -> dict[str, Any]:
    """Build the `ContractTermSync` payload expected by Money."""
    term_name = name or term.description or f"{contract.contract_no} ({term.billing_period or 'month'})"
    start = term.start_date or contract.start_date
    end = min(d for d in (term.end_date, contract.end_date) if d is not None) if (term.end_date or contract.end_date) else None
    amount = str(Decimal(str(term.amount))) if term.amount is not None else None
    fee_percent = str(Decimal(str(term.fee_percent))) if term.fee_percent is not None else None
    minimum_fee = str(Decimal(str(term.minimum_fee))) if term.minimum_fee is not None else None
    return {
        "organization_id": str(contract.organization_id),
        "id": str(term.id),
        "customer": billing_view(client),
        "contract_id": str(contract.id),
        "name": term_name[:255],
        "currency": contract.currency or "INR",
        "period": PERIOD_MAP.get(term.billing_period or "month", "month"),
        "bill_timing": term.bill_timing or "advance",
        "prorate_first_period": True if term.prorate is None else bool(term.prorate),
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "status": contract.status,
        "offering_id": str(offering_id) if offering_id else None,
        "description": term.description or term_name,
        "amount": amount,
        "fee_type": term.fee_type or "fixed",
        "fee_percent": fee_percent,
        "minimum_fee": minimum_fee,
        "attributes": {
            "contract_no": contract.contract_no,
            "contract_type": contract.contract_type,
        },
        "version": int(version if version is not None else (contract.version or 1)),
    }


def _offering_for_term(contract_terms: list[ContractTerm], payment_term: ContractPaymentTerm) -> Optional[uuid.UUID]:
    if not contract_terms:
        return None
    if payment_term.quotation_line_no is not None:
        idx = payment_term.quotation_line_no - 1
        if 0 <= idx < len(contract_terms):
            return contract_terms[idx].offering_id
    for ct in contract_terms:
        if ct.billing_model == "recurring":
            return ct.offering_id
    return contract_terms[0].offering_id


async def queue_contract_terms(
    session: AsyncSession,
    contract: Contract,
    *,
    terms: Optional[list[ContractPaymentTerm]] = None,
    client: Optional[Client] = None,
) -> int:
    """Queue upsert outbox rows for all recurring payment terms of `contract`."""
    if terms is None:
        terms = list(
            (await session.execute(
                select(ContractPaymentTerm)
                .where(
                    ContractPaymentTerm.contract_id == contract.id,
                    ContractPaymentTerm.trigger_type == "recurring",
                )
                .order_by(ContractPaymentTerm.seq)
            )).scalars().all()
        )
    else:
        terms = [t for t in terms if t.trigger_type == "recurring"]
    if not terms:
        return 0
    if client is None:
        client = await session.get(Client, contract.client_id)
    if client is None:
        return 0
    contract_items = list(
        (await session.execute(
            select(ContractTerm).where(ContractTerm.contract_id == contract.id)
        )).scalars().all()
    )
    for term in terms:
        offering_id = _offering_for_term(contract_items, term)
        payload = contract_term_payload(contract, client, term, offering_id=offering_id)
        session.add(Outbox(
            organization_id=contract.organization_id,
            event_type=SYNC_EVENT,
            aggregate_type="revenue.contract_term",
            aggregate_id=term.id,
            payload=payload,
        ))
    return len(terms)


def queue_contract_term_delete(session: AsyncSession, organization_id: uuid.UUID, term_id: uuid.UUID) -> None:
    session.add(Outbox(
        organization_id=organization_id,
        event_type=DELETE_EVENT,
        aggregate_type="revenue.contract_term",
        aggregate_id=term_id,
        payload={"organization_id": str(organization_id), "id": str(term_id)},
    ))
