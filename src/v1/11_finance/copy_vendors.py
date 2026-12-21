"""
One-off: copy vendors from Assets (`vendors`) and Revenue (`service_providers`) into Money's
`vendors` table with the same ids (Money plan step 4.3).

    python copy_vendors.py --assets-url <url> --revenue-url <url>            # report only
    python copy_vendors.py --assets-url <url> --revenue-url <url> --apply    # write in one transaction
    python copy_vendors.py --revenue-url <url> --org <uuid>                  # one organization

Clashes (same name or GSTIN, different ids) are listed and NOT copied; resolve those by hand.
"""
import argparse
import os
import sys
import uuid

from sqlalchemy import create_engine

from config import settings
from services.vendor_copy import copy_vendors


def _sync_url(url: str) -> str:
    return url.replace("+aiomysql", "+pymysql").replace("+aiosqlite", "")


def main(
    target_url: str,
    assets_url: str | None,
    revenue_url: str | None,
    organization_id: uuid.UUID | None,
    apply: bool,
) -> int:
    target_engine = create_engine(_sync_url(target_url))
    assets_engine = create_engine(_sync_url(assets_url)) if assets_url else None
    revenue_engine = create_engine(_sync_url(revenue_url)) if revenue_url else None
    try:
        report = copy_vendors(
            target_engine,
            assets_engine=assets_engine,
            revenue_engine=revenue_engine,
            organization_id=organization_id,
            apply=apply,
        )
    finally:
        target_engine.dispose()
        if assets_engine is not None:
            assets_engine.dispose()
        if revenue_engine is not None:
            revenue_engine.dispose()

    for item in report.items:
        extra = f" ({item.reason})" if item.reason else (f" -> {item.code}" if item.code else "")
        print(f"  [{item.action.upper():5}] {item.source:7} {item.source_id} {item.name}{extra}")

    verb = "copied" if apply else "would copy (report only; add --apply)"
    print(f"Summary: new={report.new_count} same={report.same_count} clash={len(report.clashes)} {verb}={report.copied if apply else report.new_count}")
    return 1 if report.clashes else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--assets-url", default=os.environ.get("ASSETS_DATABASE_URL"), help="Assets database URL")
    parser.add_argument("--revenue-url", default=os.environ.get("REVENUE_DATABASE_URL"), help="Revenue database URL")
    parser.add_argument("--target-url", default=settings.database_url, help="Money database URL (defaults to FINANCE DATABASE_URL)")
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="write new vendors in one transaction (default: report only)")
    args = parser.parse_args()
    if not args.assets_url and not args.revenue_url:
        parser.error("Provide at least one of --assets-url or --revenue-url")
    sys.exit(main(args.target_url, args.assets_url, args.revenue_url, args.org, args.apply))
