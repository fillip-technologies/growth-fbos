"""
One-off (gap plan E10): open budget and KPI-target approvals raised before the approval engine had
only the requester as approver, whom the self-approval check refuses. This starts them again under
today's policies, with real approvers. Requests someone already decided a step of are left alone.

    python reroute_open_requests.py              # report only
    python reroute_open_requests.py --apply      # do it
    python reroute_open_requests.py --kind management.budget --apply

Run after the migrations 6a1d9aab036c. Safe to repeat: a request once rerouted has real approvers
and is rerouted again the same way only while still undecided.
"""

import argparse
import asyncio

import httpx

from config import settings
from database.session import _session_factory, dispose_engine
from services.identity_client import IdentityClient
from services.reroute import reroute_open_requests

DEFAULT_KINDS = ["management.budget", "management.kpi_target"]


async def main(kinds: list[str], apply: bool) -> None:
    async with httpx.AsyncClient(base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds) as http:
        identity = IdentityClient(http, settings.internal_service_token)
        async with _session_factory() as session:
            report = await reroute_open_requests(session, identity, kinds, apply)
    verb = "rerouted" if apply else "would be rerouted (report only; add --apply)"
    print(f"{report.checked} open request(s) checked; {report.rerouted} {verb}")
    for kind, count in sorted(report.by_kind.items()):
        print(f"  {kind}: {count}")
    print(f"  left alone (a step already decided): {report.left_decided}; no policy matches: {report.no_policy}")
    await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kind", action="append", help="a subject type (repeatable); default: budgets and KPI targets")
    parser.add_argument("--apply", action="store_true", help="reroute them (default: report only)")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.kind or DEFAULT_KINDS, arguments.apply))
