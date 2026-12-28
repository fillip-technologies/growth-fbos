"""Pure unit tests for services/payroll_rules.py (no database access)."""

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

from services.payroll_rules import (
    AttendanceInput,
    DayDecisionInput,
    LatePermissionInput,
    LeaveInput,
    PolicyInput,
    calculate_late_deduction,
    compute_payslip_money,
    evaluate_month_days,
    money,
)

WORKER_ID = uuid.uuid4()
UNIT_A = uuid.uuid4()
UNIT_B = uuid.uuid4()


def _utc(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=timezone.utc)


def _eval(
    start: date,
    end: date,
    *,
    policy: PolicyInput | None = None,
    weekly_off_days: set[int] | None = None,
    holiday_dates: set[date] | None = None,
    attendance: list[AttendanceInput] | None = None,
    leaves: list[LeaveInput] | None = None,
    decisions: list[DayDecisionInput] | None = None,
    permissions: list[LatePermissionInput] | None = None,
    unit_id: uuid.UUID | None = UNIT_A,
):
    return evaluate_month_days(
        worker_id=WORKER_ID,
        worker_unit_id=unit_id,
        employed_from=start,
        employed_to=end,
        policy=policy or PolicyInput(),
        weekly_off_days=weekly_off_days if weekly_off_days is not None else set(),
        holiday_dates=holiday_dates or set(),
        attendance_by_date={a.work_date: a for a in (attendance or [])},
        leaves=leaves or [],
        decisions_by_date={d.work_date: d for d in (decisions or [])},
        permissions=permissions or [],
    )


def test_rule_1_weekly_off_and_holiday_beat_leave_and_explicit_status_beats_calendar():
    d_sun = date(2026, 10, 4)  # Sunday
    d_hol = date(2026, 10, 5)  # Holiday via attendance
    d_work_sun = date(2026, 10, 11)  # Sunday, explicit present + late
    d_abs_hol = date(2026, 10, 12)  # Calendar holiday, explicit absent

    unpaid_leave = LeaveInput(
        plan_name="Unpaid", is_paid=False, start_date=d_sun, end_date=d_hol, days_count=Decimal("2")
    )
    res = _eval(
        d_sun,
        d_abs_hol,
        weekly_off_days={6},
        holiday_dates={d_abs_hol},
        attendance=[
            AttendanceInput(uuid.uuid4(), d_hol, "holiday", is_late=True, late_minutes=30),
            AttendanceInput(uuid.uuid4(), d_work_sun, "present", _utc(d_work_sun, 10), is_late=True, late_minutes=20),
            AttendanceInput(uuid.uuid4(), d_abs_hol, "absent"),
        ],
        leaves=[unpaid_leave],
    )
    by_date = {line["date"]: line for line in res.day_lines}

    # Sunday inside unpaid leave: no cut, never late
    assert by_date[d_sun.isoformat()]["kind"] == "weekly_off"
    assert by_date[d_sun.isoformat()]["cut_days"] == 0.0
    assert by_date[d_sun.isoformat()]["late"] is None

    # Explicit holiday inside unpaid leave with is_late: no cut, never late
    assert by_date[d_hol.isoformat()]["kind"] == "holiday"
    assert by_date[d_hol.isoformat()]["cut_days"] == 0.0
    assert by_date[d_hol.isoformat()]["late"] is None
    assert by_date[d_hol.isoformat()]["late_minutes"] == 0

    # Explicit present on Sunday beats calendar weekly off (so late is evaluated!)
    assert by_date[d_work_sun.isoformat()]["kind"] == "present"
    assert by_date[d_work_sun.isoformat()]["late"] == "counted"

    # Explicit absent on calendar holiday beats calendar holiday (cuts 1.0)
    assert by_date[d_abs_hol.isoformat()]["kind"] == "absent"
    assert by_date[d_abs_hol.isoformat()]["cut_days"] == 1.0

    assert res.unpaid_leave_days == Decimal("0")
    assert res.unpaid_days == Decimal("1.0")


def test_rule_2_full_day_leave_paid_unpaid_override_and_worked_on_leave():
    d1, d2, d3, d4 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 4)
    leaves = [
        LeaveInput("CL", is_paid=False, start_date=d1, end_date=d1, days_count=Decimal("1")),
        LeaveInput("EL", is_paid=True, start_date=d2, end_date=d2, days_count=Decimal("1")),
        LeaveInput("CL", is_paid=False, start_date=d3, end_date=d3, days_count=Decimal("1")),
        LeaveInput("CL", is_paid=False, start_date=d4, end_date=d4, days_count=Decimal("1")),
    ]
    decisions = [
        DayDecisionInput(d2, leave_paid=False),  # override paid plan -> unpaid
        DayDecisionInput(d3, leave_paid=True),   # override unpaid plan -> paid
    ]
    attendance = [
        AttendanceInput(uuid.uuid4(), d4, "present", clock_in_time=_utc(d4, 9), clock_out_time=_utc(d4, 18)),
    ]
    res = _eval(d1, d4, attendance=attendance, leaves=leaves, decisions=decisions)
    by_date = {line["date"]: line for line in res.day_lines}

    assert by_date[d1.isoformat()]["cut_days"] == 1.0
    assert by_date[d1.isoformat()]["leave"][0]["paid"] is False
    assert by_date[d1.isoformat()]["missing"] is False

    assert by_date[d2.isoformat()]["cut_days"] == 1.0
    assert by_date[d2.isoformat()]["leave"][0]["paid"] is False

    assert by_date[d3.isoformat()]["cut_days"] == 0.0
    assert by_date[d3.isoformat()]["leave"][0]["paid"] is True

    # Clocked in on unpaid full-day leave -> worked day, no leave cut, note explains it
    assert by_date[d4.isoformat()]["cut_days"] == 0.0
    assert by_date[d4.isoformat()]["note"] is not None
    assert "leave" in by_date[d4.isoformat()]["note"].lower()

    assert res.unpaid_leave_days == Decimal("2.0")
    assert res.unpaid_days == Decimal("2.0")


def test_rule_3_half_day_leave_combinations():
    d1, d2, d3, d4, d5 = (date(2026, 10, day) for day in range(1, 6))
    leaves = [
        # d1: paid half-day + absent -> cuts 0.5 (attendance)
        LeaveInput("EL", True, d1, d1, Decimal("0.5"), "first_half"),
        # d2: unpaid half-day + half_day attendance -> cuts 0.5 (leave explains half_day)
        LeaveInput("CL", False, d2, d2, Decimal("0.5"), "second_half"),
        # d3: paid half-day + half_day attendance -> cuts 0.0
        LeaveInput("EL", True, d3, d3, Decimal("0.5"), "first_half"),
        # d4: two half-day leaves, one paid and one unpaid -> cuts 0.5
        LeaveInput("EL", True, d4, d4, Decimal("0.5"), "first_half"),
        LeaveInput("CL", False, d4, d4, Decimal("0.5"), "second_half"),
        # d5: unpaid legacy half-day (full_day, days_count=0.5) + missing attendance -> cuts 0.5, missing=True
        LeaveInput("CL", False, d5, d5, Decimal("0.5"), "full_day"),
    ]
    attendance = [
        AttendanceInput(uuid.uuid4(), d1, "absent", is_late=True, late_minutes=30),
        AttendanceInput(uuid.uuid4(), d2, "half_day", _utc(d2, 9, 30), is_late=True, late_minutes=25),
        AttendanceInput(uuid.uuid4(), d3, "half_day", _utc(d3, 14, 0), is_late=True, late_minutes=20),
    ]
    res = _eval(d1, d5, policy=PolicyInput(half_day_cut=True), attendance=attendance, leaves=leaves)
    by_date = {line["date"]: line for line in res.day_lines}

    assert by_date[d1.isoformat()]["cut_days"] == 0.5
    assert by_date[d1.isoformat()]["late"] is None  # first_half leave is never late

    assert by_date[d2.isoformat()]["cut_days"] == 0.5
    assert by_date[d2.isoformat()]["late"] == "counted"  # second_half leave CAN be late

    assert by_date[d3.isoformat()]["cut_days"] == 0.0
    assert by_date[d3.isoformat()]["late"] is None  # first_half leave is never late

    assert by_date[d4.isoformat()]["cut_days"] == 0.5
    assert len(by_date[d4.isoformat()]["leave"]) == 2
    assert by_date[d4.isoformat()]["missing"] is False

    assert by_date[d5.isoformat()]["cut_days"] == 0.5
    assert by_date[d5.isoformat()]["missing"] is True

    assert res.unpaid_leave_days == Decimal("1.5")
    assert res.unpaid_days == Decimal("2.0")
    assert res.half_days == Decimal("0")  # explained by leaves


def test_rule_4_short_leave_never_cuts():
    d1, d2 = date(2026, 10, 1), date(2026, 10, 2)
    leaves = [
        LeaveInput("Short", False, d1, d1, Decimal("0"), "short_leave"),
        LeaveInput("Short", False, d2, d2, Decimal("0"), "short_leave"),
    ]
    attendance = [AttendanceInput(uuid.uuid4(), d1, "absent")]
    res = _eval(d1, d2, attendance=attendance, leaves=leaves)
    by_date = {line["date"]: line for line in res.day_lines}

    assert by_date[d1.isoformat()]["cut_days"] == 1.0
    assert by_date[d1.isoformat()]["leave"][0]["part"] == "short_leave"
    assert by_date[d2.isoformat()]["cut_days"] == 0.0
    assert by_date[d2.isoformat()]["missing"] is True
    assert res.unpaid_leave_days == Decimal("0")


def test_rule_5_and_6_absent_half_day_switch_and_missing():
    d1, d2, d3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)
    attendance = [
        AttendanceInput(uuid.uuid4(), d1, "absent"),
        AttendanceInput(uuid.uuid4(), d2, "half_day", _utc(d2, 9)),
    ]

    off = _eval(d1, d3, policy=PolicyInput(half_day_cut=False), attendance=attendance)
    assert off.unpaid_days == Decimal("1.0")
    assert off.half_days == Decimal("1")
    assert off.day_lines[1]["cut_days"] == 0.0
    assert off.day_lines[2]["missing"] is True
    assert off.day_lines[2]["cut_days"] == 0.0

    on = _eval(d1, d3, policy=PolicyInput(half_day_cut=True), attendance=attendance)
    assert on.unpaid_days == Decimal("1.5")
    assert on.half_days == Decimal("1")
    assert on.day_lines[1]["cut_days"] == 0.5


def test_late_permission_order_and_counted_beats_permission_and_free_lates():
    days = [date(2026, 10, d) for d in range(1, 7)]
    attendance = [
        AttendanceInput(uuid.uuid4(), d, "present", _utc(d, 9, 30), is_late=True, late_minutes=30)
        for d in days
    ]
    permissions = [
        LatePermissionInput(scope="company", start_date=days[0], end_date=days[0], reason="Rain"),
        LatePermissionInput(scope="unit", unit_id=UNIT_A, start_date=days[1], end_date=days[1], reason="Power cut"),
        LatePermissionInput(scope="unit", unit_id=UNIT_B, start_date=days[2], end_date=days[2], reason="Other unit"),
        LatePermissionInput(scope="worker", worker_id=WORKER_ID, start_date=days[3], end_date=days[3], reason="Medical"),
    ]
    decisions = [
        # day 4 has a worker permission AND 1 free late left, but HR says counted -> MUST be counted and keep free late!
        DayDecisionInput(days[3], late_decision="counted", reason="Repeat"),
        # day 5 has HR allowed -> MUST not consume the free late!
        DayDecisionInput(days[4], late_decision="allowed", reason="Client call"),
    ]
    res = _eval(
        days[0],
        days[5],
        policy=PolicyInput(free_lates_per_month=1),
        attendance=attendance,
        permissions=permissions,
        decisions=decisions,
        unit_id=UNIT_A,
    )
    by_date = {line["date"]: line for line in res.day_lines}

    assert by_date[days[0].isoformat()]["late"] == "allowed"  # company perm
    assert by_date[days[1].isoformat()]["late"] == "allowed"  # matching unit perm
    assert by_date[days[2].isoformat()]["late"] == "free"     # UNIT_B did not match, consumes free late
    assert by_date[days[3].isoformat()]["late"] == "counted"  # HR counted beats worker permission
    assert by_date[days[4].isoformat()]["late"] == "allowed"  # HR allowed
    assert by_date[days[5].isoformat()]["late"] == "counted"  # free late already used on day 3
    assert res.late_count == 2
    assert res.late_allowed_count == 4


def test_counted_decision_does_not_consume_free_late():
    d1, d2 = date(2026, 10, 1), date(2026, 10, 2)
    attendance = [
        AttendanceInput(uuid.uuid4(), d1, "present", _utc(d1, 9, 30), is_late=True, late_minutes=30),
        AttendanceInput(uuid.uuid4(), d2, "present", _utc(d2, 9, 30), is_late=True, late_minutes=30),
    ]
    res = _eval(
        d1,
        d2,
        policy=PolicyInput(free_lates_per_month=1),
        attendance=attendance,
        decisions=[DayDecisionInput(d1, late_decision="counted")],
    )
    assert res.day_lines[0]["late"] == "counted"
    assert res.day_lines[1]["late"] == "free"
    assert res.late_count == 1
    assert res.late_allowed_count == 1


def test_late_deduction_methods():
    common = dict(basic_salary=Decimal("18000"), hra=Decimal("9000"), special_allowance=Decimal("3000"), days_in_month=30)
    # day_rate = 30000 / 30 = 1000.00

    assert calculate_late_deduction(
        policy=PolicyInput(late_method="none"), counted_lates=5, counted_late_minutes=200, **common
    ) == Decimal("0.00")

    # per_count: floor(5 / 3) * 0.5 * 1000 = 1 * 500 = 500.00
    assert calculate_late_deduction(
        policy=PolicyInput(late_method="per_count", lates_per_deduction=3, deduction_day_fraction=Decimal("0.50")),
        counted_lates=5,
        counted_late_minutes=200,
        **common,
    ) == Decimal("500.00")

    # per_count with 0 divisor -> safe 0.00
    assert calculate_late_deduction(
        policy=PolicyInput(late_method="per_count", lates_per_deduction=0),
        counted_lates=5,
        counted_late_minutes=200,
        **common,
    ) == Decimal("0.00")

    # fixed: 5 * 150.25 = 751.25
    assert calculate_late_deduction(
        policy=PolicyInput(late_method="fixed", fixed_amount_per_late=Decimal("150.25")),
        counted_lates=5,
        counted_late_minutes=200,
        **common,
    ) == Decimal("751.25")

    # minutes with default shift 8h: 120 * 1000 / 480 = 250.00
    assert calculate_late_deduction(
        policy=PolicyInput(late_method="minutes"),
        counted_lates=2,
        counted_late_minutes=120,
        shift_full_day_hours=None,
        **common,
    ) == Decimal("250.00")

    # minutes with 10h shift: 120 * 1000 / 600 = 200.00
    assert calculate_late_deduction(
        policy=PolicyInput(late_method="minutes"),
        counted_lates=2,
        counted_late_minutes=120,
        shift_full_day_hours=Decimal("10"),
        **common,
    ) == Decimal("200.00")


def test_money_caps_preserve_reimbursements_and_reduce_adjustments_first():
    calc = compute_payslip_money(
        employed_days=Decimal("30"),
        unpaid_days=Decimal("20"),
        days_in_month=30,
        basic_salary=Decimal("3000"),
        hra=Decimal("0"),
        special_allowance=Decimal("0"),
        pf_deduction=Decimal("180"),
        pt_deduction=Decimal("200"),
        tds_tax=Decimal("500"),
        overtime_pay=Decimal("0"),
        reimbursements_pay=Decimal("750"),
        bonus_pay=Decimal("0"),
        post_allowance_base=Decimal("0"),
        late_deduction=Decimal("800"),
        adjustment_earnings=Decimal("0"),
        adjustment_deductions=Decimal("600"),
    )
    # Earned pay = 1000. Cuts = 800 late + 600 adj = 1400 > 1000.
    # Adjustment deductions reduced first: 600 -> 200, late stays 800.
    assert calc.adjustment_deductions == Decimal("200.00")
    assert calc.late_deduction == Decimal("800.00")
    # Reimbursements (750) untouched!
    assert calc.gross_earned == Decimal("750.00")
    # Statutory: PF = 60, PT = 200, TDS = 500 -> total 760 > 750 -> TDS reduced to 490.
    assert calc.pf_amount == Decimal("60.00")
    assert calc.pt_amount == Decimal("200.00")
    assert calc.tds_amount == Decimal("490.00")
    assert calc.total_deductions == Decimal("750.00")
    assert calc.net_payable == Decimal("0.00")
    assert calc.gross_earned - calc.total_deductions == calc.net_payable


def test_money_caps_also_reduce_late_deduction_when_needed():
    calc = compute_payslip_money(
        employed_days=Decimal("30"),
        unpaid_days=Decimal("25"),
        days_in_month=30,
        basic_salary=Decimal("3000"),
        hra=Decimal("0"),
        special_allowance=Decimal("0"),
        pf_deduction=Decimal("0"),
        pt_deduction=Decimal("0"),
        tds_tax=Decimal("0"),
        overtime_pay=Decimal("0"),
        reimbursements_pay=Decimal("100"),
        bonus_pay=Decimal("0"),
        post_allowance_base=Decimal("0"),
        late_deduction=Decimal("800"),
        adjustment_earnings=Decimal("0"),
        adjustment_deductions=Decimal("400"),
    )
    # Pay = 500. Adj reduced 400 -> 0, then late reduced 800 -> 500. Reimb = 100 untouched.
    assert calc.adjustment_deductions == Decimal("0.00")
    assert calc.late_deduction == Decimal("500.00")
    assert calc.gross_earned == Decimal("100.00")
    assert calc.total_deductions == Decimal("0.00")
    assert calc.net_payable == Decimal("100.00")


def test_money_rounds_half_up():
    assert money("10.005") == Decimal("10.01")
    assert money("10.004") == Decimal("10.00")


def test_days_still_to_come_are_not_missing_attendance():
    result = evaluate_month_days(
        worker_id=uuid.uuid4(), worker_unit_id=None,
        employed_from=date(2026, 4, 1), employed_to=date(2026, 4, 3),  # Wednesday to Friday
        policy=PolicyInput(), weekly_off_days={6}, holiday_dates=set(), attendance_by_date={}, leaves=[],
        decisions_by_date={}, permissions=[], today=date(2026, 4, 2),
    )
    assert [line["missing"] for line in result.day_lines] == [True, True, False]
