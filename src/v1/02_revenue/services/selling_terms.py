"""An ongoing (recurring) offering's selling terms as quotation lines copy them, and the money of a
quotation that mixes one-time and recurring lines (retainer plan 6b, Q-R19, Q-R20).

A recurring line keeps a copy of its offering's terms when it is made, so changing the offering
later changes no quotation (or contract) already made.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional

from finance.money import ZERO, to_decimal
from models.offering import Offering

PERIOD_WORDS = {"month": "month", "quarter": "quarter", "year": "year"}


def terms_of(offering: Offering) -> Optional[dict]:
    """The terms a quotation line copies; None for an offering that isn't sold as ongoing work."""
    if offering.billing_model != "recurring":
        return None
    return {
        "billing_period": offering.billing_period or "month",
        "bill_timing": offering.bill_timing or "advance",
        "prorate_first_period": True if offering.prorate_first_period is None else offering.prorate_first_period,
        "minimum_term_periods": offering.minimum_term_periods,
        "notice_days": offering.notice_days,
        "fee_type": offering.fee_type or "fixed",
        "fee_percent": float(offering.fee_percent) if offering.fee_percent is not None else None,
        "minimum_fee": float(offering.minimum_fee) if offering.minimum_fee is not None else None,
        "inclusions": list(offering.inclusions or []),
    }


@dataclass(frozen=True)
class LineAmount:
    """One quotation line's value before tax, and its copied terms (None: one-time)."""

    amount: Decimal
    terms: Optional[dict]


@dataclass(frozen=True)
class QuoteMoney:
    one_time: Decimal
    # Per billing period ("month", "quarter", "year"): what is billed each period, before tax.
    recurring: dict[str, Decimal]
    # One-time plus each recurring line × its minimum term (one period when it has none).
    deal_value: Decimal


def quote_money(lines: Iterable[LineAmount]) -> QuoteMoney:
    one_time = ZERO
    recurring: dict[str, Decimal] = {}
    deal_value = ZERO
    for line in lines:
        amount = to_decimal(line.amount)
        if line.terms is None:
            one_time += amount
            deal_value += amount
            continue
        period = line.terms.get("billing_period") or "month"
        recurring[period] = recurring.get(period, ZERO) + amount
        deal_value += amount * (line.terms.get("minimum_term_periods") or 1)
    return QuoteMoney(one_time=one_time, recurring=recurring, deal_value=deal_value)


def terms_text(terms: Optional[dict]) -> str:
    """"per month · minimum 6 months · 30 days' notice", for the PDF; '' for a one-time line."""
    if not terms:
        return ""
    period = PERIOD_WORDS.get(terms.get("billing_period") or "month", "month")
    parts = [f"per {period}"]
    minimum = terms.get("minimum_term_periods")
    if minimum:
        parts.append(f"minimum {minimum} {period}{'s' if minimum != 1 else ''}")
    if terms.get("notice_days"):
        parts.append(f"{terms['notice_days']} days' notice")
    if terms.get("fee_type") == "percent_of_spend" and terms.get("fee_percent") is not None:
        parts.append(f"{terms['fee_percent']:g}% of ad spend")
    elif terms.get("fee_type") == "spend_rebill":
        parts.append("ad spend billed as spent")
    return " · ".join(parts)


def inclusions_text(terms: Optional[dict]) -> str:
    """"Includes each month: 12 Instagram posts, monthly report"; '' when there are none."""
    items = (terms or {}).get("inclusions") or []
    if not items:
        return ""
    period = PERIOD_WORDS.get((terms or {}).get("billing_period") or "month", "month")
    listed = ", ".join(f"{item['quantity']} {item['label']}" if item.get("quantity") else item["label"] for item in items)
    return f"Includes each {period}: {listed}"
