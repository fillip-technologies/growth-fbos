"""
One-off: send existing CRM clients to Money's customer copy (`POST /api/finance/v1/internal/customers`).

    python sync_customers.py                 # report only: per-org would send / already current
    python sync_customers.py --apply         # send missing or older copies to Money
    python sync_customers.py --org <uuid>    # one organization (with or without --apply)

Safe to repeat: compares each client's version against Money's copied `source_version` and skips
clients already current; Money's own version guard also prevents older copies overwriting newer ones.
Run BEFORE `copy_tax_setup.py` so `client_tax_profiles` find their customers in Money.
"""
import argparse
import asyncio
import sys
import uuid

import httpx

from config import settings
from database.session import async_session_factory, dispose_engine
from services.customer_sync_cli import sync_customers
from services.finance_client import FinanceClient


async def main(organization_id: uuid.UUID | None, apply: bool) -> int:
    async with httpx.AsyncClient(
        base_url=settings.finance_service_url,
        timeout=settings.finance_timeout_seconds,
    ) as http:
        finance = FinanceClient(http, settings.internal_service_token)
        report = await sync_customers(
            async_session_factory,
            finance,
            organization_id=organization_id,
            apply=apply,
        )
    await dispose_engine()

    verb = "sent" if apply else "would send (report only; add --apply)"
    if not report.orgs:
        print("No clients found.")
        return 0
    for org in report.orgs:
        count = org.sent if apply else org.would_send
        print(
            f"  org={org.organization_id} total={org.total} "
            f"already_current={org.already_current} {verb}={count}"
        )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="send clients to Money (default: report only)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.org, args.apply)))
