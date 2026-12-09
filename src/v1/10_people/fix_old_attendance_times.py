"""
One-off (gap plan G11): report or convert attendance timestamps stored as IST wall-clock before R9.

    python fix_old_attendance_times.py --before 2026-12-09              # report only
    python fix_old_attendance_times.py --before 2026-12-09 --apply      # convert to UTC

Default mode is read-only (rolls back, changes nothing). Run --apply ONCE with the R9 cut-off;
re-running --apply on already-converted rows would subtract the offset a second time.
"""

import argparse
import asyncio
from typing import Optional
import uuid

from database.session import AsyncSessionLocal, dispose_engine
from services.attendance_tz_fix import (
    DEFAULT_SOURCE_TIMEZONE,
    fix_old_attendance_times,
    parse_cutoff,
    parse_source_zone,
)


async def main(before: str, timezone_name: str, org_id: Optional[uuid.UUID], apply: bool) -> None:
    zone = parse_source_zone(timezone_name)
    cutoff = parse_cutoff(before, zone)
    async with AsyncSessionLocal() as session:
        report = await fix_old_attendance_times(
            session,
            cutoff,
            source_timezone=timezone_name,
            organization_id=org_id,
            apply=apply,
        )
    verb = "converted to UTC" if apply else "would be converted to UTC (report only; add --apply)"
    print(
        f"Cut-off {report.cutoff_local.isoformat()} ({report.source_timezone}): "
        f"{report.total_rows} row(s) {verb}"
    )
    print(f"  daily_attendance: {report.attendance_rows}")
    print(f"  attendance_regularizations: {report.regularization_rows}")
    await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--before",
        required=True,
        help="Cut-off date (YYYY-MM-DD) or ISO datetime; rows clocked strictly before this are included",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_SOURCE_TIMEZONE,
        help=f"Source wall-clock timezone of old rows (default: {DEFAULT_SOURCE_TIMEZONE})",
    )
    parser.add_argument(
        "--organization-id",
        type=uuid.UUID,
        default=None,
        help="Optional organization UUID to scope the report/fix to one organization",
    )
    parser.add_argument("--apply", action="store_true", help="convert rows in place (default: report only)")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.before, arguments.timezone, arguments.organization_id, arguments.apply))
