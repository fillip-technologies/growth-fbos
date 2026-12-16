"""
One-off: every existing contract with contract_type='amc' that has no matching row in `amcs`
gets an AMC linked to it under a per-organization "Imported AMC" plan.

    python backfill_amcs.py                 # report only: which contracts would get AMCs
    python backfill_amcs.py --apply         # create them (one transaction per organization)
    python backfill_amcs.py --org <uuid>    # one organization (with or without --apply)

Checks every candidate contract across organizations first; if any fails validation, makes no changes.
Safe to repeat: already-linked contracts are skipped.
"""

import argparse
import asyncio
import sys
import uuid

from database.session import async_session_factory, dispose_engine
from services.amc_backfill import backfill_amcs


async def main(organization_id: uuid.UUID | None, apply: bool) -> int:
    report = await backfill_amcs(async_session_factory, organization_id=organization_id, apply=apply)
    await dispose_engine()

    if report.errors:
        print(f"Found {len(report.errors)} validation issue(s); no changes were made:")
        for err in report.errors:
            print(f"  ERROR: {err}")
        return 1

    verb = "created" if apply else "would be created (report only; add --apply)"
    print(
        f"{report.checked} AMC contract(s) checked; "
        f"{len(report.candidates)} without AMC row ({report.created if apply else len(report.candidates)} {verb})"
    )
    for cand in report.candidates:
        print(
            f"  org={cand.organization_id} contract={cand.contract_no} "
            f"status={cand.contract_status}->{cand.amc_status} "
            f"dates={cand.start_date}..{cand.end_date} price={cand.price} {cand.currency}"
        )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="create the AMCs (default: report only)")
    arguments = parser.parse_args()
    sys.exit(asyncio.run(main(arguments.org, arguments.apply)))
