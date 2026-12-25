"""Pure leave rules shared across leave, attendance, payroll, and internal feeds."""

from datetime import date
from decimal import Decimal


def is_half_day_request(day_part: str, start_date: date, end_date: date, days_count: Decimal) -> bool:
    """True for explicit half days and legacy one-day requests with days_count < 1."""
    if day_part in ("first_half", "second_half"):
        return True
    return day_part == "full_day" and start_date == end_date and Decimal(str(days_count)) < 1
