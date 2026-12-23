"""
What came in and what the books and history hold for projects, over their whole life (data import plan, D).

The gateway's project money view asks this for up to 200 projects at once. Everything here is read with a fixed
number of queries, whatever the number of projects.

Received (cash, TDS counted, GST included):
- A payment collected (`confirmed`, `partially_refunded`, `refunded`) counts with the cash it brought, the TDS
  reported on it and the TDS withheld per invoice it settled. History payments (before the books start date) count
  too: that is what they are kept for.
- Each rupee of a payment belongs to one project, once:
    * what it settled on an invoice made for a project goes to that project;
    * what it settled on a contract's invoice (an invoice with no project) goes to that contract;
    * everything else (unallocated money, money on invoices with neither) goes to the project the payment is
      tagged with, or to nobody when it is not tagged.
  So a payment tagged with this project and allocated to one of its invoices counts once, and one tagged here but
  allocated to another project's invoice counts there, not here.
- A refund (not failed or cancelled) takes back from every part of its payment in the part's share of the payment.
- Pending and failed payments count for nothing.

Costs: the books (expense accounts, lines carrying the project), plus history-only expenses (approved ones: waiting
and rejected expenses are not costs yet). A history expense posts nothing, so the two never overlap. Payroll posts
nothing against a project, so salaries never appear here: team cost is worked out separately from the team rows.
An expense in a currency other than the books' posts nothing; it is named, never added.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable, Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.money import ZERO, to_decimal
from models.finance import Expense
from models.invoice import Invoice
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from models.payment import Payment, PaymentAllocation, Refund
from services.posting import BOOKS_CURRENCY, IN_BOOKS

COLLECTED_PAYMENT_STATUSES = ("confirmed", "partially_refunded", "refunded")
EXCLUDED_REFUND_STATUSES = ("failed", "cancelled")
MAX_PROJECTS = 200
_CHUNK = 400
CENT = Decimal("0.01")


@dataclass(frozen=True)
class ProjectAsked:
    work_unit_id: uuid.UUID
    contract_id: Optional[uuid.UUID] = None
    # The project's workstreams at every depth. Their money is the project's: asked together, each rupee counts once.
    members: tuple[uuid.UUID, ...] = ()


def owners(asked: list["ProjectAsked"]) -> dict[uuid.UUID, uuid.UUID]:
    """Each asked project and each of its workstreams -> the project they are counted under. A project asked on its
    own always counts as itself."""
    owner: dict[uuid.UUID, uuid.UUID] = {}
    for item in asked:
        for member in item.members:
            owner[member] = item.work_unit_id
    for item in asked:
        owner[item.work_unit_id] = item.work_unit_id
    return owner


@dataclass(frozen=True)
class Alloc:
    """What a payment settled on one invoice (cash plus TDS), and whose invoice that is."""

    amount: Decimal
    project: Optional[uuid.UUID]
    contract: Optional[uuid.UUID]


@dataclass(frozen=True)
class PaymentFacts:
    id: uuid.UUID
    currency: str
    tag: Optional[uuid.UUID]
    funds: Decimal  # cash + TDS reported on the payment + TDS withheld on the invoices it settled
    refunds: Decimal
    allocs: tuple[Alloc, ...] = ()


# --------------------------------------------------------------------------- the rule (pure)


def shares(payment: PaymentFacts) -> dict[object, Decimal]:
    """The payment's funds, net of refunds, by owner: a project id, ("contract", id) or None (no project)."""
    parts: dict[object, Decimal] = defaultdict(Decimal)
    assigned = ZERO
    for alloc in payment.allocs:
        owner: object = alloc.project if alloc.project is not None else (("contract", alloc.contract) if alloc.contract is not None else None)
        if owner is None:
            continue  # settled an invoice of no project and no contract: it stays with the payment's own tag
        parts[owner] += alloc.amount
        assigned += alloc.amount
    parts[payment.tag] += payment.funds - assigned
    if payment.funds > ZERO and payment.refunds > ZERO:
        keep = (payment.funds - payment.refunds) / payment.funds
        return {owner: amount * keep for owner, amount in parts.items()}
    return dict(parts)


def beyond_contract(payment: PaymentFacts, project: uuid.UUID, contract: uuid.UUID) -> Decimal:
    """For a project with a contract, whose contract billing already holds what settled the contract's
    invoices: the part of a payment tagged with the project that billing does not hold."""
    if payment.tag != project:
        return ZERO
    part = shares(payment).get(project, ZERO)
    settled_in_billing = sum(
        (a.amount for a in payment.allocs if a.project == project and a.contract == contract), ZERO
    )
    if payment.funds > ZERO and payment.refunds > ZERO:
        settled_in_billing *= (payment.funds - payment.refunds) / payment.funds
    return part - settled_in_billing


def _rolled_up(payment: PaymentFacts, owner: dict[uuid.UUID, uuid.UUID]) -> PaymentFacts:
    """The payment with every workstream replaced by the project it counts under, so a payment tagged to a
    workstream and allocated to the main project's invoice (or the reverse) is one owner, not two."""
    if not owner:
        return payment
    return PaymentFacts(
        payment.id, payment.currency, owner.get(payment.tag, payment.tag) if payment.tag else None, payment.funds, payment.refunds,
        tuple(Alloc(a.amount, owner.get(a.project, a.project) if a.project else None, a.contract) for a in payment.allocs),
    )


def tally(payments: Iterable[PaymentFacts], asked: list[ProjectAsked]) -> tuple[dict, dict, dict]:
    """(received by project and currency, beyond-contract by project and currency, unassigned by currency + count)."""
    owner = owners(asked)
    received: dict[uuid.UUID, dict[str, Decimal]] = {a.work_unit_id: defaultdict(Decimal) for a in asked}
    beyond: dict[uuid.UUID, dict[str, Decimal]] = {a.work_unit_id: defaultdict(Decimal) for a in asked if a.contract_id}
    contracts = {a.work_unit_id: a.contract_id for a in asked if a.contract_id}
    unassigned: dict[str, Decimal] = defaultdict(Decimal)
    unassigned_count = 0
    for payment in payments:
        payment = _rolled_up(payment, owner)
        parts = shares(payment)
        for project in received:
            if project in parts:
                received[project][payment.currency] += parts[project]
        for project, contract in contracts.items():
            beyond[project][payment.currency] += beyond_contract(payment, project, contract)
        left = parts.get(None, ZERO)
        if left > ZERO:
            unassigned[payment.currency] += left
            unassigned_count += 1
    return received, beyond, {"count": unassigned_count, "amounts": unassigned}


# --------------------------------------------------------------------------- reads


def _chunks(items: list, size: int = _CHUNK) -> Iterable[list]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def _payment_facts(
    session: AsyncSession, org_id: uuid.UUID, project_ids: list[uuid.UUID], client_id: Optional[uuid.UUID]
) -> list[PaymentFacts]:
    ids: set[uuid.UUID] = set()
    for chunk in _chunks(project_ids):
        tagged = select(Payment.id).where(
            Payment.organization_id == org_id, Payment.work_unit_id.in_(chunk), Payment.status.in_(COLLECTED_PAYMENT_STATUSES)
        )
        settling = (
            select(PaymentAllocation.payment_id)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .join(Payment, Payment.id == PaymentAllocation.payment_id)
            .where(
                Invoice.organization_id == org_id, Invoice.work_unit_id.in_(chunk),
                Payment.organization_id == org_id, Payment.status.in_(COLLECTED_PAYMENT_STATUSES),
            )
        )
        ids |= set((await session.execute(tagged)).scalars()) | set((await session.execute(settling)).scalars())
    if client_id is not None:
        ids |= set((await session.execute(
            select(Payment.id).where(
                Payment.organization_id == org_id, Payment.client_id == client_id, Payment.work_unit_id.is_(None),
                Payment.status.in_(COLLECTED_PAYMENT_STATUSES),
            )
        )).scalars())
    if not ids:
        return []
    payments: list[Payment] = []
    allocations: dict[uuid.UUID, list[tuple[PaymentAllocation, Optional[uuid.UUID], Optional[uuid.UUID]]]] = defaultdict(list)
    refunds: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    for chunk in _chunks(list(ids)):
        payments += list((await session.execute(select(Payment).where(Payment.id.in_(chunk)))).scalars())
        for allocation, project, contract in await session.execute(
            select(PaymentAllocation, Invoice.work_unit_id, Invoice.contract_id)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .where(PaymentAllocation.payment_id.in_(chunk))
        ):
            allocations[allocation.payment_id].append((allocation, project, contract))
        for payment_id, amount in await session.execute(
            select(Refund.payment_id, func.sum(Refund.amount))
            .where(Refund.payment_id.in_(chunk), Refund.status.notin_(EXCLUDED_REFUND_STATUSES))
            .group_by(Refund.payment_id)
        ):
            refunds[payment_id] += to_decimal(amount)
    facts = []
    for payment in payments:
        rows = allocations.get(payment.id, [])
        withheld = sum((to_decimal(a.tds_amount) + to_decimal(a.gst_tds_amount) for a, _, _ in rows), ZERO)
        facts.append(PaymentFacts(
            id=payment.id,
            currency=(payment.currency or BOOKS_CURRENCY).upper(),
            tag=payment.work_unit_id,
            funds=to_decimal(payment.amount) + to_decimal(payment.tds_amount) + withheld,
            refunds=refunds.get(payment.id, ZERO),
            allocs=tuple(
                Alloc(to_decimal(a.amount) + to_decimal(a.tds_amount) + to_decimal(a.gst_tds_amount), project, contract)
                for a, project, contract in rows
            ),
        ))
    return facts


async def books_costs(session: AsyncSession, org_id: uuid.UUID, project_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """What the books charge to each project over its whole life: expense lines, less credits."""
    found: dict[uuid.UUID, Decimal] = {}
    for chunk in _chunks(project_ids):
        found.update(await _books_costs(session, org_id, chunk))
    return found


async def _books_costs(session: AsyncSession, org_id: uuid.UUID, project_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    rows = await session.execute(
        select(JournalLine.work_unit_id, func.sum(JournalLine.debit - JournalLine.credit))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(
            JournalEntry.organization_id == org_id, JournalEntry.status.in_(IN_BOOKS),
            JournalEntry.currency == BOOKS_CURRENCY, LedgerAccount.account_type == "expense",
            JournalLine.work_unit_id.in_(project_ids),
        )
        .group_by(JournalLine.work_unit_id)
    )
    return {project: to_decimal(total) for project, total in rows}


async def expense_costs(
    session: AsyncSession, org_id: uuid.UUID, project_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, dict[str, Decimal]], dict[uuid.UUID, set[str]]]:
    """(history-only costs by project and currency, currencies of approved expenses the books could not take).

    A tax that cannot be claimed back (`gst_split` none) is part of the cost, as the books post it."""
    history: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    outside: dict[uuid.UUID, set[str]] = defaultdict(set)
    rows = []
    for chunk in _chunks(project_ids):
        rows += (await session.execute(
            select(Expense.work_unit_id, Expense.currency, Expense.history_only, Expense.amount, Expense.tax_amount, Expense.gst_split)
            .where(
                Expense.organization_id == org_id, Expense.work_unit_id.in_(chunk), Expense.approval_status == "approved",
            )
        )).all()
    for project, currency, is_history, amount, tax, split in rows:
        currency = (currency or BOOKS_CURRENCY).upper()
        total = to_decimal(amount) + (to_decimal(tax) if split == "none" else ZERO)
        if is_history:
            history[project][currency] += total
        elif currency != BOOKS_CURRENCY:
            outside[project].add(currency)
    return history, outside


async def project_money(
    session: AsyncSession,
    org_id: uuid.UUID,
    asked: list[ProjectAsked],
    *,
    include_costs: bool,
    client_id: Optional[uuid.UUID] = None,
) -> dict:
    unique = list(dict.fromkeys(a.work_unit_id for a in asked))
    if len(unique) > MAX_PROJECTS:
        raise ValidationFailedError("projects", f"Ask for at most {MAX_PROJECTS} projects at a time.")
    projects = list({a.work_unit_id: a for a in asked}.values())
    ids = [p.work_unit_id for p in projects]
    owner = owners(projects)
    units = list(dict.fromkeys([*ids, *owner]))  # the projects and all their workstreams
    received: dict = {}
    beyond: dict = {}
    unassigned: dict = {"count": 0, "amounts": {}}
    if ids or client_id is not None:
        received, beyond, unassigned = tally(await _payment_facts(session, org_id, units, client_id), projects)
    books: dict = {}
    history: dict = {}
    outside: dict = {}
    if include_costs and ids:
        books_by_unit = await books_costs(session, org_id, units)
        history_by_unit, outside_by_unit = await expense_costs(session, org_id, units)
        books = {}
        for unit, amount in books_by_unit.items():
            books[owner[unit]] = books.get(owner[unit], ZERO) + amount
        history = defaultdict(lambda: defaultdict(Decimal))
        for unit, by_currency in history_by_unit.items():
            for currency, amount in by_currency.items():
                history[owner[unit]][currency] += amount
        outside = defaultdict(set)
        for unit, currencies in outside_by_unit.items():
            outside[owner[unit]] |= currencies

    def money(amounts: dict) -> dict[str, str]:
        return {cur: f"{amount.quantize(CENT):.2f}" for cur, amount in sorted(amounts.items()) if amount != ZERO}

    data = []
    for project in projects:
        row: dict = {
            "work_unit_id": project.work_unit_id,
            "received": money(received.get(project.work_unit_id, {})),
            "received_beyond_contract": money(beyond.get(project.work_unit_id, {})),
            "costs": None,
        }
        if include_costs:
            row["costs"] = {
                "books": f"{books.get(project.work_unit_id, ZERO).quantize(CENT):.2f}",
                "history": money(history.get(project.work_unit_id, {})),
                "outside_books_currencies": sorted(outside.get(project.work_unit_id, set())),
            }
        data.append(row)
    result: dict = {"data": data}
    if client_id is not None:
        result["unassigned_payments"] = {"count": unassigned["count"], "amounts": money(unassigned["amounts"])}
    return result
