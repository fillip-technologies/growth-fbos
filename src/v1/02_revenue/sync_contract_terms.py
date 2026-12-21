"""
One-off: mirror existing recurring ContractPaymentTerm rows into Money's subscriptions register (step 5.5).

    python sync_contract_terms.py                 # report only
    python sync_contract_terms.py --apply         # send to Money
    python sync_contract_terms.py --org <uuid>    # one organization

Safe to repeat: Money upserts idempotently by `id = payment_term_id` and ignores older versions.
"""
import argparse
import asyncio
import sys
import uuid

import httpx
from sqlalchemy import select

from config import settings
from database.session import async_session_factory, dispose_engine
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from services.contract_term_sync import _offering_for_term, contract_term_payload
from services.finance_client import FinanceClient


async def sync_terms(session_factory, finance: FinanceClient, *, organization_id: uuid.UUID | None, apply: bool) -> dict[str, int]:
    async with session_factory() as session:
        query = (
            select(ContractPaymentTerm, Contract, Client)
            .join(Contract, Contract.id == ContractPaymentTerm.contract_id)
            .join(Client, Client.id == Contract.client_id)
            .where(ContractPaymentTerm.trigger_type == "recurring")
            .order_by(Contract.organization_id, Contract.contract_no, ContractPaymentTerm.seq)
        )
        if organization_id is not None:
            query = query.where(Contract.organization_id == organization_id)
        rows = (await session.execute(query)).all()
        contract_ids = {c.id for _, c, _ in rows}
        items_by_contract: dict[uuid.UUID, list[ContractTerm]] = {cid: [] for cid in contract_ids}
        if contract_ids:
            for item in (await session.execute(
                select(ContractTerm).where(ContractTerm.contract_id.in_(contract_ids))
            )).scalars().all():
                items_by_contract[item.contract_id].append(item)

    total = len(rows)
    sent = 0
    for term, contract, client in rows:
        offering_id = _offering_for_term(items_by_contract.get(contract.id, []), term)
        payload = contract_term_payload(contract, client, term, offering_id=offering_id)
        action = "SYNC" if apply else "WOULD_SYNC"
        print(f"  [{action}] {contract.contract_no} term={term.id} period={payload['period']} status={payload['status']}")
        if apply:
            await finance.sync_contract_term(payload)
            sent += 1
    return {"total": total, "sent": sent}


async def main(organization_id: uuid.UUID | None, apply: bool) -> int:
    async with httpx.AsyncClient(
        base_url=settings.finance_service_url,
        timeout=settings.finance_timeout_seconds,
    ) as http:
        finance = FinanceClient(http, settings.internal_service_token)
        result = await sync_terms(async_session_factory, finance, organization_id=organization_id, apply=apply)
    await dispose_engine()
    verb = "sent" if apply else "would send (report only; add --apply)"
    print(f"Summary: total={result['total']} {verb}={result['sent'] if apply else result['total']}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="send recurring contract terms to Money (default: report only)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.org, args.apply)))
