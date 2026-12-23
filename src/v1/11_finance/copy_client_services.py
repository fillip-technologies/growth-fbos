"""
One-off: copy Revenue `client_services` into Money's `subscriptions` table with the same ids
(Money plan phase 5, step 5.6, P5-b).

    python copy_client_services.py --revenue-url <url>            # report only
    python copy_client_services.py --revenue-url <url> --apply    # write in one transaction
    python copy_client_services.py --revenue-url <url> --org <uuid>

`next_bill_date` is always left empty so copied services are not billed twice; turn billing on
per row once verified. Missing customer copies are skipped and listed.
"""
import argparse
import os
import sys
import uuid

from sqlalchemy import create_engine

from config import settings
from services.client_service_copy import copy_client_services


def _sync_url(url: str) -> str:
    return url.replace("+aiomysql", "+pymysql").replace("+aiosqlite", "")


def main(target_url: str, revenue_url: str, organization_id: uuid.UUID | None, apply: bool) -> int:
    target_engine = create_engine(_sync_url(target_url))
    revenue_engine = create_engine(_sync_url(revenue_url))
    try:
        report = copy_client_services(
            target_engine,
            revenue_engine,
            organization_id=organization_id,
            apply=apply,
        )
    finally:
        target_engine.dispose()
        revenue_engine.dispose()

    for item in report.items:
        extra = f" billing={item.billing}" if item.action == "new" else ""
        reason = f" ({item.reason})" if item.reason else ""
        print(f"  [{item.action.upper():4}] {item.source_id} {item.name}{extra}{reason}")

    verb = "copied" if apply else "would copy (report only; add --apply)"
    print(
        f"Summary: new={report.new_count} same={report.same_count} skip={len(report.skipped)} "
        f"{verb}={report.copied if apply else report.new_count}"
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--revenue-url", default=os.environ.get("REVENUE_DATABASE_URL"), help="Revenue database URL")
    parser.add_argument("--target-url", default=settings.database_url, help="Money database URL (defaults to FINANCE DATABASE_URL)")
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="write subscriptions in one transaction (default: report only)")
    args = parser.parse_args()
    if not args.revenue_url:
        parser.error("Provide --revenue-url or set REVENUE_DATABASE_URL")
    sys.exit(main(args.target_url, args.revenue_url, args.org, args.apply))
