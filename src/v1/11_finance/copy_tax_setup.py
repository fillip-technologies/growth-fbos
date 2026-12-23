"""
One-off: copy tax setup, billing settings and billing number series from Revenue's database into Money
with the same UUIDs (Money plan phase 2, P2-h).

    python copy_tax_setup.py --source-url <revenue-db-url>                  # report only
    python copy_tax_setup.py --source-url <revenue-db-url> --apply          # write in one transaction
    python copy_tax_setup.py --source-url <revenue-db-url> --org <uuid>     # one organization

Checks every row before writing anything; safe to repeat (existing rows are skipped).
Run this BEFORE Revenue's drop migration (a7/d9e0f1a2b3c4).
"""
import argparse
import os
import sys
import uuid

from sqlalchemy import create_engine

from config import settings
from services.tax_setup_copy import copy_tax_setup


def _sync_url(url: str) -> str:
    return url.replace("+aiomysql", "+pymysql").replace("+aiosqlite", "")


def main(source_url: str, target_url: str, organization_id: uuid.UUID | None, apply: bool) -> int:
    source_engine = create_engine(_sync_url(source_url))
    target_engine = create_engine(_sync_url(target_url))
    try:
        report = copy_tax_setup(source_engine, target_engine, organization_id=organization_id, apply=apply)
    finally:
        source_engine.dispose()
        target_engine.dispose()

    if report.errors:
        print(f"Found {len(report.errors)} validation issue(s); no changes were made:")
        for err in report.errors:
            print(f"  ERROR: {err}")
        return 1

    action = "copied" if apply else "would copy (report only; add --apply)"
    for row in report.counts:
        count = row.copied if apply else row.to_copy
        print(f"  {row.table}: source={row.source} skipped={row.skipped} {action}={count}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--source-url",
        default=os.environ.get("REVENUE_DATABASE_URL"),
        help="Revenue database URL (or set REVENUE_DATABASE_URL)",
    )
    parser.add_argument(
        "--target-url",
        default=settings.database_url,
        help="Money database URL (defaults to FINANCE DATABASE_URL)",
    )
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="write rows in one transaction (default: report only)")
    args = parser.parse_args()
    if not args.source_url:
        parser.error("--source-url (or REVENUE_DATABASE_URL) is required")
    sys.exit(main(args.source_url, args.target_url, args.org, args.apply))
