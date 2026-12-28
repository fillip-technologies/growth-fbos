"""Pure payroll day, late, and money rules (no database access)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
import uuid

from services.leave_rules import is_half_day_request

ZERO = Decimal("0.00")
HALF = Decimal("0.5")
ONE = Decimal("1.0")
PENNY = Decimal("0.01")


def money(value: Decimal | int | str) -> Decimal:
    """Round a monetary value once to 0.01 half up."""
    return Decimal(str(value)).quantize(PENNY, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class PolicyInput:
    late_method: str = "none"  # none | per_count | fixed | minutes
    free_lates_per_month: int = 0
    lates_per_deduction: int = 3
    deduction_day_fraction: Decimal = Decimal("0.50")
    fixed_amount_per_late: Decimal = Decimal("0.00")
    half_day_cut: bool = False


@dataclass(frozen=True)
class AttendanceInput:
    attendance_id: Optional[uuid.UUID]
    work_date: date
    status: str  # present | half_day | absent | holiday | weekly_off | on_leave | regularized
    clock_in_time: Optional[datetime] = None
    clock_out_time: Optional[datetime] = None
    is_late: bool = False
    late_minutes: int = 0


@dataclass(frozen=True)
class LeaveInput:
    plan_name: str
    is_paid: bool
    start_date: date
    end_date: date
    days_count: Decimal
    day_part: str = "full_day"


@dataclass(frozen=True)
class DayDecisionInput:
    work_date: date
    late_decision: Optional[str] = None  # None | allowed | counted
    leave_paid: Optional[bool] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class LatePermissionInput:
    scope: str  # company | unit | worker
    start_date: date
    end_date: date
    unit_id: Optional[uuid.UUID] = None
    worker_id: Optional[uuid.UUID] = None
    reason: str = ""


@dataclass(frozen=True)
class DayEvaluation:
    day_lines: list[dict]
    unpaid_days: Decimal
    unpaid_leave_days: Decimal
    half_days: Decimal
    late_count: int
    late_allowed_count: int
    counted_late_minutes: int


@dataclass(frozen=True)
class PayslipMoney:
    payable_days: Decimal
    unpaid_days: Decimal
    basic_earned: Decimal
    allowances_earned: Decimal
    overtime_pay: Decimal
    reimbursements_pay: Decimal
    bonus_pay: Decimal
    post_allowance_pay: Decimal
    attendance_cut: Decimal
    late_deduction: Decimal
    adjustment_earnings: Decimal
    adjustment_deductions: Decimal
    gross_earned: Decimal
    pf_amount: Decimal
    pt_amount: Decimal
    tds_amount: Decimal
    total_deductions: Decimal
    net_payable: Decimal


_SCOPE_PRIORITY = {"worker": 0, "unit": 1, "company": 2}


def _matching_permission(
    permissions: list[LatePermissionInput],
    worker_id: uuid.UUID,
    worker_unit_id: Optional[uuid.UUID],
    work_date: date,
) -> Optional[LatePermissionInput]:
    matches = [
        perm
        for perm in permissions
        if perm.start_date <= work_date <= perm.end_date
        and (
            perm.scope == "company"
            or (perm.scope == "unit" and worker_unit_id is not None and perm.unit_id == worker_unit_id)
            or (perm.scope == "worker" and perm.worker_id == worker_id)
        )
    ]
    if not matches:
        return None
    matches.sort(key=lambda p: _SCOPE_PRIORITY.get(p.scope, 9))
    return matches[0]


def _classify_leaves(leaves: list[LeaveInput]) -> tuple[list[LeaveInput], list[LeaveInput], list[LeaveInput]]:
    full_leaves: list[LeaveInput] = []
    half_leaves: list[LeaveInput] = []
    short_leaves: list[LeaveInput] = []
    for lv in leaves:
        day_part = lv.day_part or "full_day"
        if day_part == "short_leave":
            short_leaves.append(lv)
        elif is_half_day_request(day_part, lv.start_date, lv.end_date, lv.days_count):
            half_leaves.append(lv)
        else:
            full_leaves.append(lv)
    return full_leaves, half_leaves, short_leaves


def _iso_dt(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def evaluate_month_days(
    *,
    worker_id: uuid.UUID,
    worker_unit_id: Optional[uuid.UUID],
    employed_from: date,
    employed_to: date,
    policy: PolicyInput,
    weekly_off_days: set[int],
    holiday_dates: set[date],
    attendance_by_date: dict[date, AttendanceInput],
    leaves: list[LeaveInput],
    decisions_by_date: dict[date, DayDecisionInput],
    permissions: list[LatePermissionInput],
    today: Optional[date] = None,
) -> DayEvaluation:
    """
    Evaluate every employed day in [employed_from, employed_to] according to the payroll review rules.
    Days after `today` have not happened yet, so they are never flagged as missing attendance.
    """
    if employed_from > employed_to:
        return DayEvaluation(
            day_lines=[],
            unpaid_days=Decimal("0"),
            unpaid_leave_days=Decimal("0"),
            half_days=Decimal("0"),
            late_count=0,
            late_allowed_count=0,
            counted_late_minutes=0,
        )

    day_lines: list[dict] = []
    total_unpaid_days = Decimal("0")
    total_unpaid_leave_days = Decimal("0")
    total_half_days = Decimal("0")
    late_count = 0
    late_allowed_count = 0
    counted_late_minutes = 0
    free_remaining = max(0, int(policy.free_lates_per_month or 0))

    current = employed_from
    while current <= employed_to:
        att = attendance_by_date.get(current)
        decision = decisions_by_date.get(current)
        day_leaves = [lv for lv in leaves if lv.start_date <= current <= lv.end_date]
        full_leaves, half_leaves, short_leaves = _classify_leaves(day_leaves)

        def effective_paid(lv: LeaveInput) -> bool:
            if decision is not None and decision.leave_paid is not None:
                return bool(decision.leave_paid)
            return bool(lv.is_paid)

        leave_entries = [
            {
                "plan": lv.plan_name,
                "part": lv.day_part or "full_day",
                "paid": effective_paid(lv),
            }
            for lv in day_leaves
        ]

        cut_days = Decimal("0")
        unpaid_leave_cut = Decimal("0")
        is_off_day = False
        missing = False
        note: Optional[str] = None
        kind = "present"

        # Rule 1: Weekly off or holiday. Explicit attendance status wins over the company calendar.
        if att is not None:
            if att.status in ("weekly_off", "holiday"):
                is_off_day = True
                kind = att.status
        else:
            if current in holiday_dates:
                is_off_day = True
                kind = "holiday"
            elif current.weekday() in weekly_off_days:
                is_off_day = True
                kind = "weekly_off"

        if is_off_day:
            cut_days = Decimal("0")
        elif full_leaves:
            # Rule 2: Approved full-day leave. Clocking in turns it into a worked day with no leave cut.
            if att is not None and att.clock_in_time is not None:
                kind = att.status if att.status else "present"
                note = "Worked on leave day"
                if att.status == "half_day":
                    total_half_days += Decimal("1")
                    if policy.half_day_cut:
                        cut_days = HALF
            else:
                kind = "leave"
                paid = effective_paid(full_leaves[0])
                if not paid:
                    unpaid_leave_cut = ONE
                    cut_days = ONE
        elif half_leaves:
            # Rule 3: Approved half-day leave(s). Two half-day leaves make a full day.
            covered_halves = half_leaves[:2]
            for lv in covered_halves:
                if not effective_paid(lv):
                    unpaid_leave_cut += HALF
            if len(covered_halves) >= 2:
                kind = "leave"
                cut_days = min(ONE, unpaid_leave_cut)
            else:
                extra_cut = Decimal("0")
                if att is None:
                    missing = True
                    kind = "half_leave"
                elif att.status == "absent":
                    extra_cut = HALF
                    kind = "absent"
                elif att.status == "half_day":
                    # The leave explains the half day; no additional cut.
                    kind = "half_day"
                else:
                    kind = att.status
                cut_days = min(ONE, unpaid_leave_cut + extra_cut)
        else:
            # Rules 4, 5, 6: Short leave never cuts; handle attendance status or missing attendance.
            if att is None:
                kind = "missing"
                missing = True
                cut_days = Decimal("0")
            elif att.status == "absent":
                kind = "absent"
                cut_days = ONE
            elif att.status == "half_day":
                kind = "half_day"
                total_half_days += Decimal("1")
                cut_days = HALF if policy.half_day_cut else Decimal("0")
            else:
                kind = att.status
                cut_days = Decimal("0")

        cut_days = min(ONE, cut_days)
        unpaid_leave_cut = min(ONE, unpaid_leave_cut)
        total_unpaid_days += cut_days
        total_unpaid_leave_days += unpaid_leave_cut

        # Late evaluation: only days with is_late, not cut in full, not an off day, and no first-half leave.
        has_first_half_leave = any((lv.day_part or "full_day") == "first_half" for lv in half_leaves)
        late_status: Optional[str] = None
        late_reason: Optional[str] = None
        day_late_minutes = att.late_minutes if (att is not None and not is_off_day and not has_first_half_leave) else 0

        late_eligible = (
            att is not None
            and bool(att.is_late)
            and not is_off_day
            and cut_days < ONE
            and not has_first_half_leave
        )
        if late_eligible:
            if decision is not None and decision.late_decision == "counted":
                late_status = "counted"
                late_reason = decision.reason or "Marked counted by HR"
                late_count += 1
                counted_late_minutes += max(0, int(att.late_minutes or 0))
            elif decision is not None and decision.late_decision == "allowed":
                late_status = "allowed"
                late_reason = decision.reason or "Allowed by HR"
                late_allowed_count += 1
            else:
                perm = _matching_permission(permissions, worker_id, worker_unit_id, current)
                if perm is not None:
                    late_status = "allowed"
                    late_reason = perm.reason or f"Permission ({perm.scope})"
                    late_allowed_count += 1
                elif free_remaining > 0:
                    free_remaining -= 1
                    late_status = "free"
                    late_reason = "Within monthly free lates"
                    late_allowed_count += 1
                else:
                    late_status = "counted"
                    late_reason = "Late"
                    late_count += 1
                    counted_late_minutes += max(0, int(att.late_minutes or 0))

        day_lines.append(
            {
                "date": current.isoformat(),
                "kind": kind,
                "attendance_id": str(att.attendance_id) if (att is not None and att.attendance_id is not None) else None,
                "clock_in": _iso_dt(att.clock_in_time) if att is not None else None,
                "clock_out": _iso_dt(att.clock_out_time) if att is not None else None,
                "late_minutes": int(day_late_minutes or 0),
                "late": late_status,
                "late_reason": late_reason,
                "leave": leave_entries,
                "cut_days": float(cut_days),
                "missing": missing and (today is None or current <= today),
                "note": note,
            }
        )
        current = date.fromordinal(current.toordinal() + 1)

    return DayEvaluation(
        day_lines=day_lines,
        unpaid_days=total_unpaid_days,
        unpaid_leave_days=total_unpaid_leave_days,
        half_days=total_half_days,
        late_count=late_count,
        late_allowed_count=late_allowed_count,
        counted_late_minutes=counted_late_minutes,
    )


def calculate_late_deduction(
    *,
    policy: PolicyInput,
    basic_salary: Decimal,
    hra: Decimal,
    special_allowance: Decimal,
    days_in_month: int,
    counted_lates: int,
    counted_late_minutes: int,
    shift_full_day_hours: Optional[Decimal] = None,
) -> Decimal:
    """Compute the monthly late deduction, rounded once half up."""
    if counted_lates <= 0 or days_in_month <= 0 or policy.late_method == "none":
        return ZERO

    day_rate = (basic_salary + hra + special_allowance) / Decimal(days_in_month)

    if policy.late_method == "per_count":
        divisor = int(policy.lates_per_deduction or 0)
        if divisor <= 0:
            return ZERO
        blocks = counted_lates // divisor
        raw = Decimal(blocks) * Decimal(policy.deduction_day_fraction) * day_rate
        return money(raw)

    if policy.late_method == "fixed":
        raw = Decimal(counted_lates) * Decimal(policy.fixed_amount_per_late)
        return money(raw)

    if policy.late_method == "minutes":
        if counted_late_minutes <= 0:
            return ZERO
        hours = Decimal(shift_full_day_hours) if (shift_full_day_hours and shift_full_day_hours > 0) else Decimal("8")
        raw = Decimal(counted_late_minutes) * day_rate / (hours * Decimal("60"))
        return money(raw)

    return ZERO


def compute_payslip_money(
    *,
    employed_days: Decimal,
    unpaid_days: Decimal,
    days_in_month: int,
    basic_salary: Decimal,
    hra: Decimal,
    special_allowance: Decimal,
    pf_deduction: Decimal,
    pt_deduction: Decimal,
    tds_tax: Decimal,
    overtime_pay: Decimal,
    reimbursements_pay: Decimal,
    bonus_pay: Decimal,
    post_allowance_base: Decimal,
    late_deduction: Decimal,
    adjustment_earnings: Decimal,
    adjustment_deductions: Decimal,
    post_allowance_earned: Optional[Decimal] = None,
) -> PayslipMoney:
    """
    Compute final payslip money.
    - Late and one-off deductions lower gross and are NOT in total_deductions (PF + PT + TDS).
    - If cuts exceed pay (excluding reimbursements), reduce adjustment deductions first, then late deduction.
    - If statutory deductions exceed gross_earned, reduce TDS first, then PT, then PF.
    - Reimbursements are never eaten by late or one-off deductions.
    """
    month_days = Decimal(days_in_month)
    payable_days = max(employed_days - unpaid_days, Decimal("0"))
    prorate_ratio = payable_days / month_days if month_days > 0 else Decimal("0")

    basic_earned = money(basic_salary * prorate_ratio)
    allowances_earned = money((hra + special_allowance) * prorate_ratio)
    post_allowance_pay = (
        money(post_allowance_earned)
        if post_allowance_earned is not None
        else money(post_allowance_base * prorate_ratio)
    )
    ot_pay = money(overtime_pay)
    reimb_pay = money(reimbursements_pay)
    bonus = money(bonus_pay)
    adj_earn = money(adjustment_earnings)
    adj_ded = money(adjustment_deductions)
    late_ded = money(late_deduction)

    attendance_cut = money((basic_salary + hra + special_allowance + post_allowance_base) * (unpaid_days / month_days)) if month_days > 0 else ZERO

    pay_before_cuts = basic_earned + allowances_earned + ot_pay + bonus + post_allowance_pay + adj_earn
    excess_cuts = (late_ded + adj_ded) - pay_before_cuts
    if excess_cuts > ZERO:
        cut_adj = min(adj_ded, excess_cuts)
        adj_ded -= cut_adj
        excess_cuts -= cut_adj
        cut_late = min(late_ded, excess_cuts)
        late_ded -= cut_late

    pay = pay_before_cuts - late_ded - adj_ded
    gross_earned = pay + reimb_pay

    pf_amt = money(pf_deduction * prorate_ratio)
    pt_amt = money(pt_deduction)
    tds_amt = money(tds_tax)
    excess_stat = (pf_amt + pt_amt + tds_amt) - gross_earned
    if excess_stat > ZERO:
        cut_tds = min(tds_amt, excess_stat)
        tds_amt -= cut_tds
        excess_stat -= cut_tds
        cut_pt = min(pt_amt, excess_stat)
        pt_amt -= cut_pt
        excess_stat -= cut_pt
        cut_pf = min(pf_amt, excess_stat)
        pf_amt -= cut_pf

    total_deductions = pf_amt + pt_amt + tds_amt
    net_payable = gross_earned - total_deductions

    return PayslipMoney(
        payable_days=payable_days,
        unpaid_days=unpaid_days,
        basic_earned=basic_earned,
        allowances_earned=allowances_earned,
        overtime_pay=ot_pay,
        reimbursements_pay=reimb_pay,
        bonus_pay=bonus,
        post_allowance_pay=post_allowance_pay,
        attendance_cut=attendance_cut,
        late_deduction=late_ded,
        adjustment_earnings=adj_earn,
        adjustment_deductions=adj_ded,
        gross_earned=gross_earned,
        pf_amount=pf_amt,
        pt_amount=pt_amt,
        tds_amount=tds_amt,
        total_deductions=total_deductions,
        net_payable=net_payable,
    )
