"""
Ongoing (retainer) contracts and their monthly recurring revenue (MRR), retainer plan B6.

A contract is a retainer while one of its recurring payment terms runs: from the contract's start
to the term's or the contract's end, whichever is first. Its MRR is what those terms commit to
per month: a fixed fee per month (a quarterly fee is a third, a yearly one a twelfth), and the
minimum of a fee on ad spend. Ad spend billed back is the customer's money passing through, not
revenue we earn, so it adds nothing.

Movement over a period compares each contract's MRR on the day before it starts with its MRR on
its last day: from nothing is new, to nothing is lost, else more or less. An amendment
(`parent_contract_id`) counts with the contract it amends, so replacing a contract is a change
in its fee, not a loss and a new customer.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.billing.strategies import PERIOD_MONTHS
from finance.money import ZERO, to_decimal
from models.client import Client
from models.contract import Contract, ContractPaymentTerm
from schemas.common import Money
from schemas.opportunity import ClientRef
from schemas.retainers import (
    MrrMovement, RetainerFee, RetainerList, RetainerRow, RetainerSummary,
)
from services.contract_months import contract_months, month_range

# Contracts that ran (or run): a draft or one waiting for its signature has committed nothing yet.
COUNTED_STATUSES = ("active", "completed", "terminated", "expired")
DEFAULT_CURRENCY = "INR"


@dataclass
class _Retainer:
    contract: Contract
    terms: list[ContractPaymentTerm]

    def window(self, term: ContractPaymentTerm) -> tuple[date, Optional[date]]:
        ends = [d for d in (term.end_date, self.contract.end_date) if d is not None]
        start = max(self.contract.start_date, term.start_date) if term.start_date else self.contract.start_date
        return start, min(ends) if ends else None

    def runs_between(self, first: date, last: date) -> bool:
        for term in self.terms:
            start, end = self.window(term)
            if start <= last and (end is None or end >= first):
                return True
        return False

    def mrr_on(self, day: date) -> Decimal:
        total = ZERO
        for term in self.terms:
            start, end = self.window(term)
            if start <= day and (end is None or day <= end):
                total += monthly_value(term)
        return total


def monthly_value(term: ContractPaymentTerm) -> Decimal:
    """What one recurring term commits to per month."""
    months = Decimal(PERIOD_MONTHS.get(term.billing_period or "month", 1))
    fee_type = term.fee_type or "fixed"
    if fee_type == "fixed":
        return to_decimal(term.amount) / months
    if fee_type == "percent_of_spend":
        return to_decimal(term.minimum_fee) / months
    return ZERO


async def _retainers(
    session: AsyncSession, org_id: uuid.UUID, client_id: Optional[uuid.UUID] = None
) -> list[_Retainer]:
    query = (
        select(Contract, ContractPaymentTerm)
        .join(ContractPaymentTerm, ContractPaymentTerm.contract_id == Contract.id)
        .where(
            Contract.organization_id == org_id,
            Contract.contract_type != "amc",
            Contract.status.in_(COUNTED_STATUSES),
            ContractPaymentTerm.trigger_type == "recurring",
        )
        .order_by(Contract.start_date, Contract.id, ContractPaymentTerm.seq)
    )
    if client_id is not None:
        query = query.where(Contract.client_id == client_id)
    found: dict[uuid.UUID, _Retainer] = {}
    for contract, term in (await session.execute(query)).all():
        found.setdefault(contract.id, _Retainer(contract, [])).terms.append(term)
    return list(found.values())


def _root(contract: Contract, by_id: dict[uuid.UUID, Contract]) -> uuid.UUID:
    seen = {contract.id}
    while contract.parent_contract_id and contract.parent_contract_id in by_id and contract.parent_contract_id not in seen:
        contract = by_id[contract.parent_contract_id]
        seen.add(contract.id)
    return contract.id


def _movement(before: Decimal, after: Decimal) -> str:
    if before <= ZERO and after > ZERO:
        return "new"
    if before > ZERO and after <= ZERO:
        return "lost"
    if after > before:
        return "more"
    if after < before:
        return "less"
    return "none"


def _summary(retainers: list[_Retainer], first: date, last: date, currency: str) -> tuple[RetainerSummary, dict[uuid.UUID, str]]:
    """MRR at the end of the period and the day before it, and how it moved, per customer contract
    (an amendment counted with what it amends). Only contracts in `currency` are added up."""
    day_before = first - timedelta(days=1)
    by_id = {r.contract.id: r.contract for r in retainers}
    groups: dict[uuid.UUID, list[Decimal]] = {}
    for retainer in retainers:
        if (retainer.contract.currency or DEFAULT_CURRENCY) != currency:
            continue
        sums = groups.setdefault(_root(retainer.contract, by_id), [ZERO, ZERO])
        sums[0] += retainer.mrr_on(day_before)
        sums[1] += retainer.mrr_on(last)

    moves = {key: _movement(before, after) for key, (before, after) in groups.items()}
    totals = {kind: [0, ZERO] for kind in ("new", "lost", "more", "less")}
    for key, (before, after) in groups.items():
        kind = moves[key]
        if kind in totals:
            totals[kind][0] += 1
            totals[kind][1] += abs(after - before)

    def money(value: Decimal) -> Money:
        return Money(amount=round(float(value), 2), currency=currency)

    def move(kind: str) -> MrrMovement:
        return MrrMovement(count=totals[kind][0], mrr=money(totals[kind][1]))

    summary = RetainerSummary(
        mrr=money(sum((after for _, after in groups.values()), ZERO)),
        mrr_previous=money(sum((before for before, _ in groups.values()), ZERO)),
        active=sum(1 for _, after in groups.values() if after > ZERO),
        new=move("new"),
        lost=move("lost"),
        more=move("more"),
        less=move("less"),
    )
    contract_moves = {r.contract.id: moves.get(_root(r.contract, by_id), "none") for r in retainers}
    return summary, contract_moves


def _main_currency(retainers: list[_Retainer]) -> tuple[str, bool]:
    counts: dict[str, int] = {}
    for retainer in retainers:
        currency = retainer.contract.currency or DEFAULT_CURRENCY
        counts[currency] = counts.get(currency, 0) + 1
    if not counts:
        return DEFAULT_CURRENCY, False
    return max(counts, key=lambda c: counts[c]), len(counts) > 1


async def mrr_summary(
    session: AsyncSession, org_id: uuid.UUID, first: date, last: date, currency: str
) -> RetainerSummary:
    """For the business summary (CEO Command Center): MRR in the summary's own currency."""
    summary, _ = _summary(await _retainers(session, org_id), first, last, currency)
    return summary


async def list_retainers(
    session: AsyncSession, org_id: uuid.UUID, month: str, client_id: Optional[uuid.UUID] = None
) -> RetainerList:
    """Every retainer that ran in `month` (YYYY-MM): its monthly fee, how it moved since the month
    before, and what was billed and paid for the month."""
    first, last, _ = month_range(month, month)
    retainers = [r for r in await _retainers(session, org_id, client_id) if r.runs_between(first, last)]
    currency, mixed = _main_currency(retainers)
    summary, moves = _summary(retainers, first, last, currency)

    client_ids = {r.contract.client_id for r in retainers}
    names = dict((await session.execute(
        select(Client.id, Client.name).where(Client.id.in_(client_ids))
    )).all()) if client_ids else {}

    rows = []
    for retainer in retainers:
        contract = retainer.contract
        billing = await contract_months(session, org_id, contract.id, month, month, None)
        rows.append(RetainerRow(
            contract_id=contract.id,
            contract_no=contract.contract_no,
            client=ClientRef(id=contract.client_id, name=names.get(contract.client_id, "")),
            status=contract.status,
            start_date=contract.start_date,
            end_date=contract.end_date,
            currency=contract.currency or DEFAULT_CURRENCY,
            monthly_fee=round(float(retainer.mrr_on(last)), 2),
            monthly_fee_before=round(float(retainer.mrr_on(first - timedelta(days=1))), 2),
            movement=moves.get(contract.id, "none"),  # type: ignore[arg-type]
            amended_from=contract.parent_contract_id,
            fees=[_fee(term, retainer.window(term)) for term in retainer.terms],
            month=billing.months[0],
        ))
    rows.sort(key=lambda row: (-row.monthly_fee, row.client.name.lower()))
    return RetainerList(month=month, currency=currency, mixed_currencies=mixed, summary=summary, data=rows)


def _fee(term: ContractPaymentTerm, window: tuple[date, Optional[date]]) -> RetainerFee:
    return RetainerFee(
        payment_term_id=term.id,
        fee_type=term.fee_type or "fixed",  # type: ignore[arg-type]
        billing_period=term.billing_period or "month",  # type: ignore[arg-type]
        amount=float(term.amount) if term.amount is not None else None,
        fee_percent=float(term.fee_percent) if term.fee_percent is not None else None,
        minimum_fee=float(term.minimum_fee) if term.minimum_fee is not None else None,
        monthly_value=round(float(monthly_value(term)), 2),
        starts_on=window[0],
        ends_on=window[1],
    )
