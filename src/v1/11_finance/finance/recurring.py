"""
Pure period, proration, uplift, and MRR calculations for Money's recurring engine
(Money plan phase 5, step 5.2).

Decimal-only money arithmetic via `finance.money`. Anchor-day stepping uses `finance.fiscal.safe_date`
so month-end starts (e.g. 31 Jan) land cleanly on 28/29 Feb and snap back to 31 Mar.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from finance.fiscal import safe_date
from finance.money import HUNDRED, ZERO, round_money, to_decimal

# Months per recurring period. `one_time` and `other` have no fixed cycle and are excluded from MRR.
PERIOD_MONTHS: dict[str, int] = {
    "month": 1,
    "quarter": 3,
    "half_year": 6,
    "year": 12,
}

# Revenue's `client_services.billing_cycle` names mapped to Money's `period` names.
CLIENT_SERVICE_CYCLE_MAP: dict[str, str] = {
    "monthly": "month",
    "quarterly": "quarter",
    "half_yearly": "half_year",
    "yearly": "year",
    "one_time": "one_time",
    "other": "other",
}

RECURRING_PERIODS = frozenset(PERIOD_MONTHS)
ALL_PERIODS = frozenset({"month", "quarter", "half_year", "year", "other", "one_time"})


def is_recurring_period(period: Optional[str]) -> bool:
    return (period or "") in PERIOD_MONTHS


def period_length_months(period: Optional[str]) -> Optional[int]:
    return PERIOD_MONTHS.get(period or "")


def add_months(day: date, months: int, *, anchor_day: Optional[int] = None) -> date:
    """Shift `day` by `months`, clamping to the target month's last day using `anchor_day`."""
    day_of_month = anchor_day if anchor_day is not None else day.day
    total = (day.month - 1) + months
    year = day.year + total // 12
    month = (total % 12) + 1
    return safe_date(year, month, day_of_month)


def next_period_start(period_start: date, period: str, *, anchor_day: Optional[int] = None) -> Optional[date]:
    months = period_length_months(period)
    if months is None:
        return None
    return add_months(period_start, months, anchor_day=anchor_day if anchor_day is not None else period_start.day)


def period_bounds(period_start: date, period: str, *, anchor_day: Optional[int] = None) -> tuple[date, date]:
    """Inclusive `(start, end)` for the period starting at `period_start`."""
    following = next_period_start(period_start, period, anchor_day=anchor_day)
    if following is None:
        return period_start, period_start
    return period_start, following - timedelta(days=1)


def period_containing(anchor_start: date, target_date: date, period: str) -> tuple[date, date]:
    """The `(start, end)` period anchored at `anchor_start` that contains `target_date`.

    For dates before `anchor_start`, returns the first period starting at `anchor_start`.
    """
    months = period_length_months(period)
    if months is None:
        return anchor_start, anchor_start
    if target_date <= anchor_start:
        return period_bounds(anchor_start, period, anchor_day=anchor_start.day)

    anchor_day = anchor_start.day
    step = 0
    while True:
        current = add_months(anchor_start, step * months, anchor_day=anchor_day)
        following = add_months(anchor_start, (step + 1) * months, anchor_day=anchor_day)
        if current <= target_date < following:
            return current, following - timedelta(days=1)
        step += 1


def calendar_periods(start: date, months: int, until: date) -> list[tuple[date, date]]:
    """Calendar-aligned periods (1st of month to last day) starting on or before `until`."""
    periods: list[tuple[date, date]] = []
    period_start = date(start.year, start.month, 1)
    while period_start <= until:
        following = add_months(period_start, months, anchor_day=1)
        periods.append((period_start, following - timedelta(days=1)))
        period_start = following
    return periods


def bill_date_for_period(period_start: date, period_end: date, bill_timing: str = "advance") -> date:
    """When a period is billed: start of period for `advance`, day after end for `arrears`."""
    if bill_timing == "arrears":
        return period_end + timedelta(days=1)
    return period_start


def prorate_amount(
    amount: Decimal,
    served_start: date,
    served_end: date,
    full_period_start: date,
    full_period_end: date,
    currency: str,
) -> Decimal:
    """Days-based proration rounded to `currency`'s minor unit."""
    base = to_decimal(amount)
    if served_end < served_start:
        return round_money(ZERO, currency)
    if served_start <= full_period_start and served_end >= full_period_end:
        return round_money(base, currency)
    full_days = (full_period_end - full_period_start).days + 1
    if full_days <= 0:
        return round_money(ZERO, currency)
    served_days = (min(served_end, full_period_end) - max(served_start, full_period_start)).days + 1
    if served_days <= 0:
        return round_money(ZERO, currency)
    return round_money(base * Decimal(served_days) / Decimal(full_days), currency)


def apply_uplift(amount: Decimal, uplift_percent: Decimal, currency: str) -> Decimal:
    """Apply a percentage renewal uplift (e.g. 5.0000 for +5%) with currency rounding."""
    base = to_decimal(amount)
    pct = to_decimal(uplift_percent)
    return round_money(base * (Decimal(1) + pct / HUNDRED), currency)


def monthly_value(amount: Optional[Decimal], period: Optional[str]) -> Decimal:
    """Normalized monthly value for MRR. Excludes `one_time` and `other` (returns 0)."""
    months = period_length_months(period)
    if months is None or amount is None:
        return ZERO
    return to_decimal(amount) / Decimal(months)


def period_label(start: date, end: date) -> str:
    """Human-readable label for a service period (matches Revenue's strategies.py)."""
    if start.month == end.month and start.year == end.year:
        return start.strftime("%B %Y")
    return f"{start.strftime('%b %Y')} – {end.strftime('%b %Y')}"


def movement_kind(before: Decimal, after: Decimal) -> str:
    """Classify MRR change between two dates (ported from Revenue `retainers.py:_movement`)."""
    b = to_decimal(before)
    a = to_decimal(after)
    if b <= ZERO and a > ZERO:
        return "new"
    if b > ZERO and a <= ZERO:
        return "lost"
    if a > b:
        return "more"
    if a < b:
        return "less"
    return "none"
