"""
How a contract's payment terms become billing schedule lines.

One strategy per `trigger_type` (advance, date, milestone, on_completion, monthly, recurring). Adding a new
way of billing (usage-based, say) is adding a strategy here; everything else about schedules
stays the same. Amounts are before tax: the invoice drafted from a line adds the tax.

A line's `due_date` is when it becomes billable. A term's `due_offset_days` is not used here: it
is how long the customer has to pay, so it sets the drafted invoice's due date instead.
"""

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable, Optional
import uuid

from finance.errors import TaxConfigError
from finance.fiscal import safe_date
from finance.money import HUNDRED, ZERO, round_money

FULL_SHARE = HUNDRED


@dataclass(frozen=True)
class ContractFacts:
    start_date: date
    end_date: Optional[date]
    basis_amount: Decimal  # value before tax that percentages are taken of
    currency: str
    # Recurring terms are planned up to this day only (their lines are made ahead as time passes).
    plan_through: Optional[date] = None


@dataclass(frozen=True)
class TermFacts:
    id: Optional[uuid.UUID]
    seq: int
    trigger_type: str
    milestone_code: Optional[str] = None
    percent: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    due_offset_days: Optional[int] = None
    end_date: Optional[date] = None
    description: Optional[str] = None
    # A recurring term that replaced another from a date (B7) runs from it; None: the contract's start.
    start_date: Optional[date] = None
    # Recurring terms: the fee per period (`amount`), month / quarter / year, billed at the
    # period's start (advance) or after it (arrears), a part period billed for its days (prorate).
    billing_period: Optional[str] = None
    bill_timing: Optional[str] = None
    prorate: Optional[bool] = None
    # fixed: `amount` per period. Worked out from the period's ad spend when billed (B4):
    # spend_rebill (the spend we paid) or percent_of_spend (`fee_percent` of it, at least `minimum_fee`).
    fee_type: str = "fixed"
    fee_percent: Optional[Decimal] = None
    minimum_fee: Optional[Decimal] = None


SPEND_FEES = ("percent_of_spend", "spend_rebill")


@dataclass(frozen=True)
class PlannedLine:
    seq: int
    milestone_type: str
    due_date: Optional[date]
    amount: Decimal
    percent: Optional[Decimal]
    description: str
    milestone_code: Optional[str] = None
    payment_term_id: Optional[uuid.UUID] = None
    # The service period a recurring line bills.
    period_start: Optional[date] = None
    period_end: Optional[date] = None


def _amount(contract: ContractFacts, term: TermFacts, share: Decimal = Decimal(1)) -> Decimal:
    if term.amount is not None:
        return round_money(term.amount * share, contract.currency)
    if term.percent is None:
        raise TaxConfigError(
            "PAYMENT_TERM_AMOUNT_MISSING", f"Payment term {term.seq} has neither an amount nor a percentage."
        )
    return round_money(contract.basis_amount * term.percent / HUNDRED * share, contract.currency)


def _single(contract: ContractFacts, term: TermFacts, due: Optional[date], label: str) -> list[PlannedLine]:
    return [PlannedLine(
        seq=term.seq, milestone_type=term.trigger_type, due_date=due, amount=_amount(contract, term),
        percent=term.percent, description=term.description or label, milestone_code=term.milestone_code,
        payment_term_id=term.id,
    )]


def plan_advance(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    return _single(contract, term, contract.start_date, "Advance")


def plan_date(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    return _single(contract, term, term.end_date or contract.start_date, "Instalment")


def plan_milestone(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    # Billable once the milestone is marked reached; it has no date of its own.
    return _single(contract, term, None, f"Milestone {term.milestone_code}" if term.milestone_code else "Milestone")


def plan_on_completion(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    return _single(contract, term, contract.end_date, "On completion")


def _months_between(start: date, end: date) -> list[date]:
    months, step = [], 0
    while True:
        total = start.month - 1 + step
        day = safe_date(start.year + total // 12, total % 12 + 1, start.day)
        if day > end:
            return months
        months.append(day)
        step += 1


def plan_monthly(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    end = term.end_date or contract.end_date
    if end is None:
        raise TaxConfigError("SCHEDULE_NEEDS_END_DATE", "Monthly billing needs the contract (or the term) to have an end date.")
    months = _months_between(contract.start_date, end)
    if not months:
        return []
    # A fixed amount is billed every month; a percentage of the contract is spread across the months.
    per_month = term.amount if term.amount is not None else None
    lines = []
    if per_month is not None:
        amounts = [round_money(per_month, contract.currency)] * len(months)
    else:
        total = _amount(contract, term)
        base = round_money(total / len(months), contract.currency)
        amounts = [base] * (len(months) - 1) + [total - base * (len(months) - 1)]
    for month_start, amount in zip(months, amounts):
        lines.append(PlannedLine(
            seq=term.seq, milestone_type="monthly", due_date=month_start, amount=amount,
            percent=None, description=term.description or f"Monthly — {month_start.strftime('%b %Y')}",
            milestone_code=term.milestone_code, payment_term_id=term.id,
        ))
    return lines


PERIOD_MONTHS = {"month": 1, "quarter": 3, "year": 12}


def _add_months(day: date, months: int) -> date:
    total = day.month - 1 + months
    return date(day.year + total // 12, total % 12 + 1, 1)


def calendar_periods(start: date, months: int, until: date) -> list[tuple[date, date]]:
    """Calendar periods of `months` months from the one `start` falls in, starting on or before
    `until`: (first day, last day). Quarters and years count from the start's month."""
    periods = []
    period_start = date(start.year, start.month, 1)
    while period_start <= until:
        following = _add_months(period_start, months)
        periods.append((period_start, following - timedelta(days=1)))
        period_start = following
    return periods


def period_label(start: date, end: date) -> str:
    if start.month == end.month and start.year == end.year:
        return start.strftime("%B %Y")
    return f"{start.strftime('%b %Y')} – {end.strftime('%b %Y')}"


def plan_recurring(contract: ContractFacts, term: TermFacts) -> list[PlannedLine]:
    """A fee every calendar period for as long as the contract runs (open-ended when it has no end),
    planned up to `contract.plan_through`. A part first or last period is billed for its days.

    A fee worked out from ad spend is billed after its period, once the spend is known. Until then its
    line holds what is certain: the minimum fee (cut to the days served), or nothing for spend billed back."""
    spend_fee = term.fee_type in SPEND_FEES
    if spend_fee:
        per_period = term.minimum_fee or ZERO
    elif term.amount is None:
        raise TaxConfigError("RECURRING_TERM_NEEDS_AMOUNT", f"Payment term {term.seq} repeats, so it needs its fee per period.")
    else:
        per_period = term.amount
    months = PERIOD_MONTHS.get(term.billing_period or "month", 1)
    ends = [d for d in (term.end_date, contract.end_date) if d is not None]
    end = min(ends) if ends else None  # whichever comes first: a changed fee's end, or the contract's
    horizon = min(d for d in (end, contract.plan_through) if d is not None) if (end or contract.plan_through) else contract.start_date
    starts = max(contract.start_date, term.start_date) if term.start_date else contract.start_date
    lines = []
    for period_start, period_end in calendar_periods(starts, months, horizon):
        served_from = max(period_start, starts)
        served_to = min(period_end, end) if end else period_end
        if served_to < served_from:
            continue
        share = Decimal(1)
        if term.prorate is not False and (served_from, served_to) != (period_start, period_end):
            share = Decimal((served_to - served_from).days + 1) / Decimal((period_end - period_start).days + 1)
        in_advance = (term.bill_timing or "advance") == "advance" and not spend_fee
        due = max(period_start if in_advance else served_to + timedelta(days=1), starts)
        lines.append(PlannedLine(
            seq=term.seq, milestone_type="recurring", due_date=due, amount=round_money(per_period * share, contract.currency),
            percent=None, description=term.description or _recurring_label(term, period_label(served_from, served_to)),
            milestone_code=term.milestone_code, payment_term_id=term.id, period_start=served_from, period_end=served_to,
        ))
    return lines


def _recurring_label(term: TermFacts, period: str) -> str:
    if term.fee_type == "spend_rebill":
        return f"Ad spend for {period}"
    if term.fee_type == "percent_of_spend":
        return f"Management fee for {period} ({float(term.fee_percent or ZERO):g}% of ad spend)"
    return f"Services for {period}"


def spend_fee_amount(term: TermFacts, minimum: Decimal, client_paid: Decimal, agency_paid: Decimal, currency: str) -> Decimal:
    """What a spend-based line bills once its period's spend is known. `minimum` is the line's
    planned amount: the minimum fee already cut to the days served (Q-R23)."""
    if term.fee_type == "spend_rebill":
        return round_money(agency_paid, currency)
    fee = round_money((client_paid + agency_paid) * (term.fee_percent or ZERO) / HUNDRED, currency)
    return max(fee, minimum)


ScheduleStrategy = Callable[[ContractFacts, TermFacts], list[PlannedLine]]

STRATEGIES: dict[str, ScheduleStrategy] = {
    "advance": plan_advance,
    "date": plan_date,
    "milestone": plan_milestone,
    "on_completion": plan_on_completion,
    "monthly": plan_monthly,
    "recurring": plan_recurring,
}


def plan_schedule(contract: ContractFacts, terms: list[TermFacts], upfront: bool) -> list[PlannedLine]:
    """Every line the contract will be billed in, in order. Upfront (or no terms): one line for everything.
    Recurring terms are always billed period by period: an open-ended fee can't be billed up front."""
    recurring = [term for term in terms if term.trigger_type == "recurring"]
    if recurring and upfront:
        once = [term for term in terms if term.trigger_type != "recurring"]
        planned = plan_schedule(contract, once, upfront=True) if once else []
        for term in recurring:
            planned.extend(plan_recurring(contract, term))
        return [replace(line, seq=position) for position, line in enumerate(planned, start=1)]
    if upfront or not terms:
        whole = TermFacts(id=None, seq=1, trigger_type="advance", percent=FULL_SHARE, description="Full contract value")
        return [replace(line, seq=1) for line in plan_advance(contract, whole)]

    planned: list[PlannedLine] = []
    for term in sorted(terms, key=lambda item: item.seq):
        strategy = STRATEGIES.get(term.trigger_type)
        if strategy is None:
            raise TaxConfigError(
                "SCHEDULE_TRIGGER_UNKNOWN", f"Payment term {term.seq} uses '{term.trigger_type}', which has no billing strategy.",
                meta={"known": sorted(STRATEGIES)},
            )
        planned.extend(strategy(contract, term))

    # Percentages adding up to 100% must bill exactly the contract value: the last line takes the rounding.
    percent_lines = [index for index, line in enumerate(planned) if line.percent is not None]
    if percent_lines and sum((planned[index].percent or ZERO) for index in percent_lines) == FULL_SHARE:
        difference = contract.basis_amount - sum((planned[index].amount for index in percent_lines), ZERO)
        last = percent_lines[-1]
        planned[last] = replace(planned[last], amount=planned[last].amount + difference)
    return [replace(line, seq=position) for position, line in enumerate(planned, start=1)]
