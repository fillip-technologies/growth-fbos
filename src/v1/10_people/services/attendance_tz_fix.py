"""
Convert pre-R9 attendance timestamps stored as local wall-clock time (IST) to UTC (gap plan G11).

Before commit cfc723a (R9), daily_attendance.clock_in_time / clock_out_time and
attendance_regularizations.requested_clock_in / requested_clock_out were written as naive local
wall-clock times. After R9, responses treat stored values as UTC, making old rows display ~5.5 hours
off for Asia/Kolkata.

Run ONCE with --apply using the R9 deploy cut-off; re-running --apply on already-converted rows
would shift them again.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.attendance import AttendanceRegularization, DailyAttendance
from services.local_time import to_utc

DEFAULT_SOURCE_TIMEZONE = "Asia/Kolkata"


@dataclass
class AttendanceTzReport:
    cutoff_local: datetime
    source_timezone: str
    attendance_rows: int = 0
    regularization_rows: int = 0
    applied: bool = False

    @property
    def total_rows(self) -> int:
        return self.attendance_rows + self.regularization_rows


def parse_source_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown timezone '{name}'") from exc


def parse_cutoff(value: str, source_zone: ZoneInfo) -> datetime:
    """
    Parse a cut-off date (YYYY-MM-DD) or ISO timestamp into naive wall-clock time in `source_zone`,
    matching how pre-R9 rows were stored.
    """
    raw = value.strip()
    if len(raw) == 10 and "T" not in raw and " " not in raw:
        try:
            return datetime.combine(date.fromisoformat(raw), time.min)
        except ValueError as exc:
            raise ValueError(f"Invalid cut-off date '{value}': expected YYYY-MM-DD or ISO datetime") from exc
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid cut-off timestamp '{value}': expected YYYY-MM-DD or ISO datetime") from exc
    if parsed.tzinfo is not None:
        return parsed.astimezone(source_zone).replace(tzinfo=None)
    return parsed


def _wall_to_utc(moment: datetime, source_zone: ZoneInfo) -> datetime:
    return to_utc(moment.replace(tzinfo=None), source_zone)


async def fix_old_attendance_times(
    session: AsyncSession,
    cutoff_local: datetime,
    *,
    source_timezone: str = DEFAULT_SOURCE_TIMEZONE,
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> AttendanceTzReport:
    """
    Count (and with `apply=True`, convert from `source_timezone` wall-clock to UTC) attendance and
    regularization rows clocked before `cutoff_local`.
    """
    source_zone = parse_source_zone(source_timezone)
    report = AttendanceTzReport(
        cutoff_local=cutoff_local,
        source_timezone=source_timezone,
        applied=apply,
    )

    att_query = select(DailyAttendance).where(
        or_(DailyAttendance.clock_in_time.is_not(None), DailyAttendance.clock_out_time.is_not(None)),
        func.coalesce(DailyAttendance.clock_in_time, DailyAttendance.clock_out_time) < cutoff_local,
    )
    reg_query = select(AttendanceRegularization).where(
        or_(
            AttendanceRegularization.requested_clock_in.is_not(None),
            AttendanceRegularization.requested_clock_out.is_not(None),
        ),
        func.coalesce(
            AttendanceRegularization.requested_clock_in,
            AttendanceRegularization.requested_clock_out,
        )
        < cutoff_local,
    )
    if organization_id is not None:
        att_query = att_query.where(DailyAttendance.organization_id == organization_id)
        reg_query = reg_query.where(AttendanceRegularization.organization_id == organization_id)

    att_rows = list((await session.execute(att_query.order_by(DailyAttendance.work_date))).scalars().all())
    reg_rows = list((await session.execute(reg_query.order_by(AttendanceRegularization.work_date))).scalars().all())

    report.attendance_rows = len(att_rows)
    report.regularization_rows = len(reg_rows)

    if not apply:
        await session.rollback()
        return report

    for row in att_rows:
        if row.clock_in_time is not None:
            row.clock_in_time = _wall_to_utc(row.clock_in_time, source_zone)
        if row.clock_out_time is not None:
            row.clock_out_time = _wall_to_utc(row.clock_out_time, source_zone)

    for reg in reg_rows:
        if reg.requested_clock_in is not None:
            reg.requested_clock_in = _wall_to_utc(reg.requested_clock_in, source_zone)
        if reg.requested_clock_out is not None:
            reg.requested_clock_out = _wall_to_utc(reg.requested_clock_out, source_zone)

    await session.commit()
    return report
