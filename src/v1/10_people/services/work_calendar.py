"""Shared work-calendar lookup and shift lateness helper for attendance and payroll."""

from __future__ import annotations

from datetime import date, datetime, time
import logging
from typing import Optional
import uuid

from exceptions import PeopleServiceError
from models.attendance import WorkShift
from schemas.attendance_import import AttendanceHolidayItem
from services.identity_client import IdentityClient

logger = logging.getLogger("people.work_calendar")
_CALENDAR_DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


async def calendar_month_rules(
    identity: Optional[IdentityClient],
    org_id: uuid.UUID,
    year: int,
    month: int,
) -> tuple[list[int], set[date], list[AttendanceHolidayItem], bool]:
    """
    Read weekly offs and month holidays from Identity's company work calendar.
    Falls back to Sunday ([6]) when no identity client is given, no company calendar is set,
    or Identity cannot answer.
    """
    if identity is None:
        return [6], set(), [], False

    try:
        raw = await identity.work_calendars(org_id)
    except PeopleServiceError as exc:
        logger.warning("Work calendar lookup failed for %s (%s); defaulting to Sunday.", org_id, exc)
        return [6], set(), [], False

    calendars = {str(c.get("id")): c for c in (raw.get("calendars") or []) if c.get("id")}
    comp_id = raw.get("company_calendar_id")
    cal = calendars.get(str(comp_id)) if comp_id else None
    if cal is None:
        return [6], set(), [], False

    weekly_hours = cal.get("weekly_hours") or {}
    has_any_hours = any(bool(weekly_hours.get(k)) for k in _CALENDAR_DAY_KEYS)
    weekly_off_days = (
        [idx for idx, key in enumerate(_CALENDAR_DAY_KEYS) if not weekly_hours.get(key)]
        if has_any_hours
        else [6]
    )

    extra_working_dates: set[date] = set()
    for wd in cal.get("working_days") or []:
        if not wd.get("hours"):
            continue
        try:
            extra_working_dates.add(date.fromisoformat(str(wd["date"])))
        except (KeyError, ValueError):
            continue

    holiday_items: list[AttendanceHolidayItem] = []
    seen_holiday_dates: set[date] = set()
    for hol in cal.get("holidays") or []:
        try:
            h_date = date.fromisoformat(str(hol["date"]))
        except (KeyError, ValueError):
            continue
        if h_date.year != year or h_date.month != month or h_date in extra_working_dates or h_date in seen_holiday_dates:
            continue
        seen_holiday_dates.add(h_date)
        holiday_items.append(AttendanceHolidayItem(date=h_date, is_half_day=bool(hol.get("is_half_day"))))

    holiday_items.sort(key=lambda item: item.date)
    full_holiday_dates = {item.date for item in holiday_items if not item.is_half_day}
    return weekly_off_days, full_holiday_dates, holiday_items, True


def evaluate_lateness(work_date: date, local_in: time, shift: Optional[WorkShift]) -> tuple[bool, int]:
    """Compare a local clock-in time against the shift start plus grace period."""
    if shift is None:
        return False, 0
    shift_start = datetime.combine(work_date, shift.start_time)
    diff_minutes = int((datetime.combine(work_date, local_in) - shift_start).total_seconds() / 60)
    if diff_minutes > (shift.grace_period_minutes or 0):
        return True, diff_minutes
    return False, 0
