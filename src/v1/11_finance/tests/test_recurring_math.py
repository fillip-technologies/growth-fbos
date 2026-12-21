"""Unit tests for pure recurring period, proration, uplift, and MRR maths (Money plan step 5.2)."""
from datetime import date
from decimal import Decimal

from finance.recurring import (
    add_months,
    apply_uplift,
    bill_date_for_period,
    calendar_periods,
    is_recurring_period,
    monthly_value,
    movement_kind,
    next_period_start,
    period_bounds,
    period_containing,
    period_label,
    period_length_months,
    prorate_amount,
)


def test_period_lengths_and_recurrence():
    assert period_length_months("month") == 1
    assert period_length_months("quarter") == 3
    assert period_length_months("half_year") == 6
    assert period_length_months("year") == 12
    assert period_length_months("one_time") is None
    assert period_length_months("other") is None
    assert is_recurring_period("month") is True
    assert is_recurring_period("one_time") is False
    assert is_recurring_period("other") is False


def test_month_end_starts_and_leap_years():
    # Common year 2025: 31 Jan -> 28 Feb -> 31 Mar -> 30 Apr
    assert add_months(date(2025, 1, 31), 1, anchor_day=31) == date(2025, 2, 28)
    assert add_months(date(2025, 2, 28), 1, anchor_day=31) == date(2025, 3, 31)
    assert add_months(date(2025, 3, 31), 1, anchor_day=31) == date(2025, 4, 30)

    # Leap year 2024: 31 Jan -> 29 Feb -> 31 Mar
    assert add_months(date(2024, 1, 31), 1, anchor_day=31) == date(2024, 2, 29)
    assert add_months(date(2024, 2, 29), 1, anchor_day=31) == date(2024, 3, 31)

    # Annual leap-day start: 29 Feb 2024 -> 28 Feb 2025 -> 29 Feb 2028
    assert next_period_start(date(2024, 2, 29), "year", anchor_day=29) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 48, anchor_day=29) == date(2028, 2, 29)
    assert period_bounds(date(2025, 1, 31), "month", anchor_day=31) == (date(2025, 1, 31), date(2025, 2, 27))
    assert period_bounds(date(2024, 1, 31), "month", anchor_day=31) == (date(2024, 1, 31), date(2024, 2, 28))


def test_period_containing():
    start = date(2025, 1, 31)
    assert period_containing(start, date(2025, 1, 10), "month") == (date(2025, 1, 31), date(2025, 2, 27))
    assert period_containing(start, date(2025, 2, 27), "month") == (date(2025, 1, 31), date(2025, 2, 27))
    assert period_containing(start, date(2025, 2, 28), "month") == (date(2025, 2, 28), date(2025, 3, 30))
    assert period_containing(start, date(2025, 3, 31), "month") == (date(2025, 3, 31), date(2025, 4, 29))
    assert period_containing(date(2025, 1, 1), date(2025, 5, 15), "quarter") == (date(2025, 4, 1), date(2025, 6, 30))


def test_calendar_periods():
    assert calendar_periods(date(2025, 1, 15), 1, date(2025, 3, 10)) == [
        (date(2025, 1, 1), date(2025, 1, 31)),
        (date(2025, 2, 1), date(2025, 2, 28)),
        (date(2025, 3, 1), date(2025, 3, 31)),
    ]


def test_advance_vs_arrears_bill_date():
    p_start, p_end = date(2026, 4, 1), date(2026, 4, 30)
    assert bill_date_for_period(p_start, p_end, "advance") == date(2026, 4, 1)
    assert bill_date_for_period(p_start, p_end, "arrears") == date(2026, 5, 1)


def test_proration():
    # Full month unchanged
    assert prorate_amount(
        Decimal("3000.00"), date(2026, 4, 1), date(2026, 4, 30), date(2026, 4, 1), date(2026, 4, 30), "INR"
    ) == Decimal("3000.00")
    # Half of a 30-day month (16..30 = 15 days)
    assert prorate_amount(
        Decimal("3000.00"), date(2026, 4, 16), date(2026, 4, 30), date(2026, 4, 1), date(2026, 4, 30), "INR"
    ) == Decimal("1500.00")
    # Leap Feb: 15..29 = 15 of 29 days
    assert prorate_amount(
        Decimal("2900.00"), date(2024, 2, 15), date(2024, 2, 29), date(2024, 2, 1), date(2024, 2, 29), "INR"
    ) == Decimal("1500.00")
    # Rounding to currency minor unit (JPY = 0 decimals)
    assert prorate_amount(
        Decimal("1000"), date(2026, 4, 1), date(2026, 4, 10), date(2026, 4, 1), date(2026, 4, 30), "JPY"
    ) == Decimal("333")
    # Empty window
    assert prorate_amount(
        Decimal("3000.00"), date(2026, 5, 1), date(2026, 4, 30), date(2026, 4, 1), date(2026, 4, 30), "INR"
    ) == Decimal("0.00")


def test_uplift_rounding():
    assert apply_uplift(Decimal("1000.00"), Decimal("5.0000"), "INR") == Decimal("1050.00")
    assert apply_uplift(Decimal("99.99"), Decimal("7.5000"), "INR") == Decimal("107.49")
    assert apply_uplift(Decimal("1000.00"), Decimal("0"), "INR") == Decimal("1000.00")
    assert apply_uplift(Decimal("1000"), Decimal("3.3333"), "JPY") == Decimal("1033")


def test_monthly_value_and_labels_and_movement():
    assert monthly_value(Decimal("12000.00"), "year") == Decimal("1000.00")
    assert monthly_value(Decimal("6000.00"), "half_year") == Decimal("1000.00")
    assert monthly_value(Decimal("3000.00"), "quarter") == Decimal("1000.00")
    assert monthly_value(Decimal("1000.00"), "month") == Decimal("1000.00")
    assert monthly_value(Decimal("5000.00"), "one_time") == Decimal("0")
    assert monthly_value(Decimal("5000.00"), "other") == Decimal("0")
    assert monthly_value(None, "month") == Decimal("0")

    assert period_label(date(2027, 1, 1), date(2027, 1, 31)) == "January 2027"
    assert period_label(date(2027, 1, 1), date(2027, 3, 31)) == "Jan 2027 – Mar 2027"

    assert movement_kind(Decimal("0"), Decimal("100")) == "new"
    assert movement_kind(Decimal("100"), Decimal("0")) == "lost"
    assert movement_kind(Decimal("100"), Decimal("150")) == "more"
    assert movement_kind(Decimal("150"), Decimal("100")) == "less"
    assert movement_kind(Decimal("100"), Decimal("100")) == "none"
