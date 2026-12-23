"""
Contract billing schedules (staged invoicing, tax-and-finance-research.md §7.8; see docs/PROJECT_BUILD_PHASES.md Phase 2).

Activating a contract builds its schedule from the payment terms (finance/billing/strategies.py),
per the organization's billing mode. Each line is invoiced on its own when it falls due (or its
milestone is reached), so GST is owed on what is billed now, not on the whole contract.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

import logging

from exceptions import ContractNotFoundError, InvalidStateTransitionError, RevenueServiceError
from finance import policies
from finance.billing.strategies import (
    SPEND_FEES,
    ContractFacts,
    PlannedLine,
    TermFacts,
    plan_recurring,
    plan_schedule,
    spend_fee_amount,
)
from finance.errors import FinanceConflictError, FinanceError, FinanceNotFoundError
from finance.money import ZERO, as_float, round_money, to_decimal
from models.billing import BillingSchedule, BillingScheduleLine
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.offering import Offering
from models.quotation import Quotation, QuotationItem
from schemas.billing import (
    BillingMilestoneReached,
    BillingScheduleLineResponse,
    BillingScheduleLineUpdate,
    BillingScheduleResponse,
)
from schemas.common import Money
from schemas.invoice import InvoiceResponse
from services import campaign_service
from services.delivery_client import DeliveryClient
from services import finance_client
from services.customer_sync import billing_view
from services.tax_service import DocumentLineSpec, legacy_rate
from services.versioning import check_version


logger = logging.getLogger("revenue.billing_schedules")


@dataclass(frozen=True)
class DraftLine:
    """A line for the invoice Money drafts: what it says, plus what the tax engine needs."""

    description: str
    offering_id: Optional[uuid.UUID]
    spec: DocumentLineSpec


def _plan_line(line: DraftLine, subscription_id: Optional[uuid.UUID] = None) -> dict:
    spec = line.spec
    payload = {
        "description": line.description,
        "offering_id": str(line.offering_id) if line.offering_id else None,
        "quantity": str(spec.quantity),
        "unit_price": str(spec.unit_price),
        "discount_amount": str(spec.discount_amount),
        "category_code": spec.category_code,
        "legacy_rate": str(spec.legacy_rate) if spec.legacy_rate is not None else None,
        "classification_code": spec.classification_code,
    }
    if subscription_id is not None:
        payload["subscription_id"] = str(subscription_id)
    return payload


class NoSpendToBillError(FinanceConflictError):
    def __init__(self) -> None:
        super().__init__("NO_SPEND_TO_BILL", "No ad spend we paid was recorded for this period, so there is nothing to bill back.")


class SpendNeedsDeliveryError(FinanceConflictError):
    def __init__(self) -> None:
        super().__init__("SPEND_LOOKUP_UNAVAILABLE", "This fee is worked out from ad spend, which can't be looked up right now.")


class ScheduleLineNotPlannedError(FinanceConflictError):
    def __init__(self, line_status: str) -> None:
        super().__init__(
            "SCHEDULE_LINE_NOT_PLANNED",
            f"This payment is {line_status}: its milestone can only be changed while it is planned.",
            meta={"status": line_status},
        )


class ScheduleLineNotMilestoneError(FinanceError):
    def __init__(self, milestone_type: str) -> None:
        super().__init__(
            "SCHEDULE_LINE_NOT_MILESTONE",
            "Only a payment due on a milestone can be pointed at a project milestone.",
            meta={"milestone_type": milestone_type},
        )


def _same_milestone_code(line_code: Optional[str], reached_code: str) -> bool:
    return line_code is not None and line_code.strip().lower() == reached_code.strip().lower()


def _billable(line: BillingScheduleLine, today: date) -> bool:
    if line.status == "ready":
        return True
    return line.status == "planned" and line.due_date is not None and line.due_date <= today


def _line_response(line: BillingScheduleLine, currency: str, today: date) -> BillingScheduleLineResponse:
    return BillingScheduleLineResponse(
        id=line.id, schedule_id=line.schedule_id, seq=line.seq, milestone_type=line.milestone_type,
        milestone_code=line.milestone_code, due_date=line.due_date,
        amount=Money(amount=as_float(to_decimal(line.amount)), currency=currency),
        percent=as_float(to_decimal(line.percent)) if line.percent is not None else None,
        description=line.description, status=line.status, billable=_billable(line, today), invoice_id=line.invoice_id,
        version=line.version, period_start=line.period_start, period_end=line.period_end,
    )


async def _schedule_response(session: AsyncSession, schedule: BillingSchedule) -> BillingScheduleResponse:
    rows = await session.execute(
        select(BillingScheduleLine).where(BillingScheduleLine.schedule_id == schedule.id).order_by(BillingScheduleLine.seq)
    )
    today = date.today()
    return BillingScheduleResponse(
        id=schedule.id, contract_id=schedule.context_id, client_id=schedule.client_id, currency=schedule.currency,
        status=schedule.status, basis_amount=Money(amount=as_float(to_decimal(schedule.basis_amount)), currency=schedule.currency),
        lines=[_line_response(line, schedule.currency, today) for line in rows.scalars().all()],
    )


@dataclass(frozen=True)
class _Item:
    """A contract item: the accepted quotation's line, else the contract term's."""

    description: str
    offering_id: Optional[uuid.UUID]
    value: Decimal  # before tax
    category: Optional[str]
    line_no: Optional[int] = None
    recurring: bool = False  # billed by its own recurring fee term


async def _contract_items(session: AsyncSession, contract: Contract) -> list[_Item]:
    if contract.accepted_quotation_id:
        quoted = await session.execute(
            select(QuotationItem).where(QuotationItem.quotation_id == contract.accepted_quotation_id).order_by(QuotationItem.line_no)
        )
        items = list(quoted.scalars().all())
        if items:
            return [
                _Item(item.description or "", item.offering_id, to_decimal(item.net_price), item.tax_category_code,
                      item.line_no, bool(item.terms))
                for item in items
            ]
    terms = await session.execute(select(ContractTerm).where(ContractTerm.contract_id == contract.id))
    return [
        _Item(term.description or "", term.offering_id, to_decimal(term.quantity) * to_decimal(term.unit_price), None)
        for term in terms.scalars().all()
    ]


async def _basis_amount(session: AsyncSession, contract: Contract) -> Decimal:
    """What the one-time payment terms' percentages are of: the value before tax, less recurring lines."""
    items = await _contract_items(session, contract)
    if any(item.recurring for item in items):
        return sum((item.value for item in items if not item.recurring), ZERO)
    if contract.accepted_quotation_id:
        quote = await session.get(Quotation, contract.accepted_quotation_id)
        if quote is not None:
            return to_decimal(quote.subtotal) - to_decimal(quote.discount_total)
    return sum((item.value for item in items), ZERO)


async def build_schedule(session: AsyncSession, contract: Contract) -> Optional[BillingSchedule]:
    """Create the contract's schedule if the billing mode wants one and it has none yet."""
    settings = await policies.load_settings(session, contract.organization_id)
    if not policies.schedules_contracts(settings):
        return None
    existing = await session.execute(select(BillingSchedule).where(BillingSchedule.context_id == contract.id))
    if existing.scalars().first() is not None:
        return None

    basis = await _basis_amount(session, contract)
    schedule = BillingSchedule(
        organization_id=contract.organization_id, context_id=contract.id, client_id=contract.client_id,
        currency=contract.currency, status="active", basis_amount=basis,
    )
    session.add(schedule)
    await session.flush()
    session.add_all(_planned_lines(schedule, await _plan(session, contract, settings, basis)))
    await session.flush()
    return schedule


async def _plan(session: AsyncSession, contract: Contract, settings, basis: Decimal) -> list[PlannedLine]:
    return plan_schedule(
        ContractFacts(contract.start_date, contract.end_date, basis, contract.currency, plan_through=plan_through(date.today())),
        await _term_facts(session, contract.id),
        upfront=policies.bills_everything_upfront(settings),
    )


def _planned_lines(schedule: BillingSchedule, planned: list[PlannedLine], first_seq: int = 0) -> list[BillingScheduleLine]:
    return [
        BillingScheduleLine(
            schedule_id=schedule.id, seq=first_seq + line.seq, milestone_type=line.milestone_type,
            milestone_code=line.milestone_code, due_date=line.due_date, amount=line.amount, percent=line.percent,
            description=line.description, payment_term_id=line.payment_term_id, status="planned",
            period_start=line.period_start, period_end=line.period_end,
        )
        for line in planned
    ]


# A recurring period is told apart by the quotation line its fee bills, since a corrected
# contract's fee terms are new rows.
SkippedPeriod = tuple[Optional[int], date]
# Lines a correction makes again: not billed, not ready, not skipped by a person.
REPLANNED_STATUSES = ("planned", "no_spend")


async def _quotation_line_nos(session: AsyncSession, contract_id: uuid.UUID) -> dict[uuid.UUID, Optional[int]]:
    rows = await session.execute(
        select(ContractPaymentTerm.id, ContractPaymentTerm.quotation_line_no).where(ContractPaymentTerm.contract_id == contract_id)
    )
    return dict(rows.all())


async def skipped_periods(session: AsyncSession, schedule: BillingSchedule) -> set[SkippedPeriod]:
    """The recurring periods a person skipped (cancelled lines), read before the terms change."""
    line_nos = await _quotation_line_nos(session, schedule.context_id)
    rows = await session.execute(
        select(BillingScheduleLine.payment_term_id, BillingScheduleLine.period_start).where(
            BillingScheduleLine.schedule_id == schedule.id,
            BillingScheduleLine.status == "cancelled",
            BillingScheduleLine.period_start.is_not(None),
        )
    )
    return {(line_nos.get(term_id), period_start) for term_id, period_start in rows.all()}


async def replan_schedule(
    session: AsyncSession, schedule: BillingSchedule, contract: Contract, skipped: set[SkippedPeriod]
) -> None:
    """A corrected contract's schedule: its planned lines are made again from the contract's
    dates and terms as they are now. Called only when nothing is invoiced or ready, so the lines
    kept are the cancelled ones; a skipped recurring period stays skipped."""
    settings = await policies.load_settings(session, contract.organization_id)
    await session.execute(
        delete(BillingScheduleLine).where(
            BillingScheduleLine.schedule_id == schedule.id,
            BillingScheduleLine.status.in_(REPLANNED_STATUSES),
            BillingScheduleLine.milestone_type != "extra_use",
        )
    )
    kept_seq = await session.scalar(
        select(func.max(BillingScheduleLine.seq)).where(BillingScheduleLine.schedule_id == schedule.id)
    )
    line_nos = await _quotation_line_nos(session, contract.id)
    planned = [
        line for line in await _plan(session, contract, settings, to_decimal(schedule.basis_amount))
        if line.period_start is None or (line_nos.get(line.payment_term_id), line.period_start) not in skipped
    ]
    session.add_all(_planned_lines(schedule, planned, first_seq=kept_seq or 0))
    await session.flush()


def plan_through(today: date) -> date:
    """Recurring fees are planned through the end of next month: this period's line and the next."""
    following = date(today.year + (today.month + 1) // 12, (today.month + 1) % 12 + 1, 1)
    return following - timedelta(days=1)


async def _term_facts(session: AsyncSession, contract_id: uuid.UUID) -> list[TermFacts]:
    rows = await session.execute(select(ContractPaymentTerm).where(ContractPaymentTerm.contract_id == contract_id))
    return [
        TermFacts(
            id=term.id, seq=term.seq, trigger_type=term.trigger_type, milestone_code=term.milestone_code,
            percent=to_decimal(term.percent) if term.percent is not None else None,
            amount=to_decimal(term.amount) if term.amount is not None else None,
            due_offset_days=term.due_offset_days, end_date=term.end_date, description=term.description,
            start_date=term.start_date,
            billing_period=term.billing_period, bill_timing=term.bill_timing, prorate=term.prorate,
            **_fee_facts(term),
        )
        for term in rows.scalars().all()
    ]


def _fee_facts(term: ContractPaymentTerm) -> dict:
    return {
        "fee_type": term.fee_type or "fixed",
        "fee_percent": to_decimal(term.fee_percent) if term.fee_percent is not None else None,
        "minimum_fee": to_decimal(term.minimum_fee) if term.minimum_fee is not None else None,
    }


def is_spend_fee(term: Optional[ContractPaymentTerm]) -> bool:
    return term is not None and term.trigger_type == "recurring" and (term.fee_type or "fixed") in SPEND_FEES


async def _settle_spend_amount(
    session: AsyncSession, delivery: Optional[DeliveryClient], contract: Contract, line: BillingScheduleLine,
    term: ContractPaymentTerm, currency: str,
) -> Decimal:
    """A spend-based line's amount from the ad spend on the contract's projects in its period (Q-R21, Q-R23)."""
    if delivery is None or line.period_start is None or line.period_end is None:
        raise SpendNeedsDeliveryError()
    try:
        project_ids = await delivery.contract_project_ids(contract.organization_id, contract.id)
    except RevenueServiceError as exc:
        raise SpendNeedsDeliveryError() from exc
    client_paid, agency_paid = await campaign_service.spend_between(
        session, contract.organization_id, project_ids, line.period_start, line.period_end, currency
    )
    facts = TermFacts(id=term.id, seq=term.seq, trigger_type=term.trigger_type, **_fee_facts(term))
    return spend_fee_amount(facts, to_decimal(line.amount), client_paid, agency_paid, currency)


RUNNING_CONTRACTS = ("active",)


async def extend_recurring_lines(session: AsyncSession, today: date) -> int:
    """Adds the lines recurring terms have come to (through next month), for running contracts.
    Each period is billed once: a line already made for a term's period is never made again."""
    rows = await session.execute(
        select(BillingSchedule, Contract)
        .join(Contract, Contract.id == BillingSchedule.context_id)
        .join(ContractPaymentTerm, ContractPaymentTerm.contract_id == Contract.id)
        .where(
            BillingSchedule.status == "active",
            Contract.status.in_(RUNNING_CONTRACTS),
            ContractPaymentTerm.trigger_type == "recurring",
        )
        .distinct()
    )
    added = 0
    through = plan_through(today)
    for schedule, contract in rows.all():
        added += await plan_recurring_lines(session, schedule, contract, through)
    await session.flush()
    return added


async def plan_recurring_lines(
    session: AsyncSession, schedule: BillingSchedule, contract: Contract, through: date
) -> int:
    """Adds one contract's recurring lines up to `through` that aren't made yet (a term's period
    is billed once: a line already made for it, even cancelled, is never made again)."""
    recurring = [term for term in await _term_facts(session, contract.id) if term.trigger_type == "recurring"]
    existing = (await session.execute(
        select(BillingScheduleLine).where(BillingScheduleLine.schedule_id == schedule.id)
    )).scalars().all()
    made = {(line.payment_term_id, line.period_start) for line in existing if line.period_start is not None}
    seq = max((line.seq for line in existing), default=0)
    facts = ContractFacts(contract.start_date, contract.end_date, ZERO, contract.currency, plan_through=through)
    added = 0
    for term in recurring:
        for line in plan_recurring(facts, term):
            if (line.payment_term_id, line.period_start) in made:
                continue
            seq += 1
            session.add(BillingScheduleLine(
                schedule_id=schedule.id, seq=seq, milestone_type=line.milestone_type, milestone_code=line.milestone_code,
                due_date=line.due_date, amount=line.amount, percent=None, description=line.description,
                payment_term_id=line.payment_term_id, status="planned", period_start=line.period_start,
                period_end=line.period_end,
            ))
            added += 1
    await session.flush()
    return added


class BillingScheduleService:
    @staticmethod
    async def list_schedules(
        session: AsyncSession, org_id: uuid.UUID, contract_id: Optional[uuid.UUID]
    ) -> list[BillingScheduleResponse]:
        query = select(BillingSchedule).where(BillingSchedule.organization_id == org_id)
        if contract_id is not None:
            query = query.where(BillingSchedule.context_id == contract_id)
        schedules = (await session.execute(query.order_by(BillingSchedule.id))).scalars().all()
        return [await _schedule_response(session, schedule) for schedule in schedules]

    @staticmethod
    async def _schedule(session: AsyncSession, org_id: uuid.UUID, schedule_id: uuid.UUID) -> BillingSchedule:
        schedule = await session.get(BillingSchedule, schedule_id)
        if schedule is None or schedule.organization_id != org_id:
            raise FinanceNotFoundError("BILLING_SCHEDULE_NOT_FOUND", f"Billing schedule '{schedule_id}' not found")
        return schedule

    @staticmethod
    async def get_schedule(session: AsyncSession, org_id: uuid.UUID, schedule_id: uuid.UUID) -> BillingScheduleResponse:
        return await _schedule_response(session, await BillingScheduleService._schedule(session, org_id, schedule_id))

    @staticmethod
    async def list_lines(
        session: AsyncSession,
        org_id: uuid.UUID,
        status: Optional[str],
        billable: Optional[bool],
        contract_id: Optional[uuid.UUID],
    ) -> list[BillingScheduleLineResponse]:
        query = (
            select(BillingScheduleLine, BillingSchedule.currency)
            .join(BillingSchedule, BillingSchedule.id == BillingScheduleLine.schedule_id)
            .where(BillingSchedule.organization_id == org_id)
        )
        if status is not None:
            query = query.where(BillingScheduleLine.status == status)
        if contract_id is not None:
            query = query.where(BillingSchedule.context_id == contract_id)
        rows = (await session.execute(query.order_by(BillingScheduleLine.due_date, BillingScheduleLine.seq))).all()
        today = date.today()
        responses = [_line_response(line, currency, today) for line, currency in rows]
        if billable is not None:
            responses = [line for line in responses if line.billable == billable]
        return responses

    @staticmethod
    async def _line(
        session: AsyncSession, org_id: uuid.UUID, schedule_id: uuid.UUID, line_id: uuid.UUID
    ) -> tuple[BillingSchedule, BillingScheduleLine]:
        schedule = await BillingScheduleService._schedule(session, org_id, schedule_id)
        line = await session.get(BillingScheduleLine, line_id)
        if line is None or line.schedule_id != schedule.id:
            raise FinanceNotFoundError("BILLING_SCHEDULE_LINE_NOT_FOUND", f"Schedule line '{line_id}' not found")
        return schedule, line

    @staticmethod
    async def update_line(
        session: AsyncSession,
        org_id: uuid.UUID,
        schedule_id: uuid.UUID,
        line_id: uuid.UUID,
        payload: BillingScheduleLineUpdate,
        if_match: Optional[str],
    ) -> BillingScheduleLineResponse:
        schedule, line = await BillingScheduleService._line(session, org_id, schedule_id, line_id)
        check_version(if_match, line.version)
        if payload.milestone_code is not None:
            if line.status != "planned":
                raise ScheduleLineNotPlannedError(line.status)
            if line.milestone_type != "milestone":
                raise ScheduleLineNotMilestoneError(line.milestone_type)
            line.milestone_code = payload.milestone_code
        if payload.status is not None:
            if line.status == "invoiced":
                raise InvalidStateTransitionError(line.status, payload.status)
            line.status = payload.status
        line.version += 1
        await session.flush()
        return _line_response(line, schedule.currency, date.today())

    @staticmethod
    async def mark_milestone_reached(
        session: AsyncSession, reached: BillingMilestoneReached
    ) -> list[BillingScheduleLineResponse]:
        """
        Makes the contract's planned payments for this milestone ready to bill: lines due on a
        milestone with the same code, or the lines due on completion. Ready, invoiced and cancelled
        lines are left as they are, so the same milestone again changes nothing.
        """
        rows = await session.execute(
            select(BillingScheduleLine, BillingSchedule.currency)
            .join(BillingSchedule, BillingSchedule.id == BillingScheduleLine.schedule_id)
            .where(
                BillingSchedule.organization_id == reached.organization_id,
                BillingSchedule.context_id == reached.contract_id,
                BillingScheduleLine.status == "planned",
                BillingScheduleLine.milestone_type == reached.milestone_type,
            )
            .order_by(BillingScheduleLine.seq)
        )
        matched = [
            (line, currency) for line, currency in rows.all()
            if reached.milestone_type == "on_completion" or _same_milestone_code(line.milestone_code, reached.milestone_code)
        ]
        for line, _currency in matched:
            line.status = "ready"
            line.version += 1
        await session.flush()
        today = date.today()
        return [_line_response(line, currency, today) for line, currency in matched]

    @staticmethod
    async def bill_line(
        session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, schedule_id: uuid.UUID, line_id: uuid.UUID,
        delivery: Optional[DeliveryClient] = None,
    ) -> InvoiceResponse:
        """Draft the invoice for one schedule line: the contract's items, scaled to the line's amount.
        A fee worked out from ad spend gets its amount from the period's spend first (B4)."""
        schedule, line = await BillingScheduleService._line(session, org_id, schedule_id, line_id)
        if line.status in ("invoiced", "cancelled"):
            raise FinanceConflictError(
                "SCHEDULE_LINE_NOT_BILLABLE", f"This schedule line is {line.status}; it can't be billed again."
            )
        contract = await session.get(Contract, schedule.context_id)
        if contract is None or contract.organization_id != org_id:
            raise ContractNotFoundError(str(schedule.context_id))
        client = await session.get(Client, contract.client_id)

        term = await session.get(ContractPaymentTerm, line.payment_term_id) if line.payment_term_id else None
        if term is not None and is_spend_fee(term):
            if line.period_end is not None and line.period_end >= date.today():
                raise FinanceConflictError(
                    "SPEND_PERIOD_NOT_OVER", "This fee is worked out from the period's ad spend: bill it once the period is over."
                )
            amount = await _settle_spend_amount(session, delivery, contract, line, term, schedule.currency)
            if amount <= ZERO:
                raise NoSpendToBillError()
            line.amount = amount
        drafted = await _draft_lines_for(session, org_id, contract, line, schedule.currency, term)
        subscription_id: Optional[uuid.UUID] = None
        if term is not None and term.trigger_type == "recurring":
            subscription_id = term.id
        elif contract.contract_type == "amc":
            subscription_id = await session.scalar(
                select(ContractPaymentTerm.id)
                .where(ContractPaymentTerm.contract_id == contract.id, ContractPaymentTerm.trigger_type == "recurring")
                .order_by(ContractPaymentTerm.seq)
                .limit(1)
            )
        due_date = date.today() + timedelta(days=term.due_offset_days) if term and term.due_offset_days is not None else None
        # Money drafts it (one invoice per schedule line, so a retry answers the same draft).
        body = await finance_client.current().draft_plan_invoice({
            "organization_id": str(org_id),
            "user_id": str(user_id),
            "customer": billing_view(client),
            "contract_id": str(contract.id),
            "schedule_line_id": str(line.id),
            "currency": schedule.currency,
            "due_date": due_date.isoformat() if due_date else None,
            "service_period_start": line.period_start.isoformat() if line.period_start and line.period_end else None,
            "service_period_end": line.period_end.isoformat() if line.period_start and line.period_end else None,
            "customer_po_number": contract.customer_po_number,
            "customer_po_date": contract.customer_po_date.isoformat() if contract.customer_po_date else None,
            "lines": [_plan_line(drafted_line, subscription_id) for drafted_line in drafted],
        })
        invoice = InvoiceResponse.model_validate(body)
        line.invoice_id, line.status = invoice.id, "invoiced"
        line.version += 1
        await session.flush()
        return invoice


def _items_billed_by(
    items: list[_Item], term: Optional[ContractPaymentTerm], *, from_quotation: bool = True
) -> list[_Item]:
    """A recurring fee bills its own quotation line; on an unquoted contract, all items."""
    if term is not None and term.trigger_type == "recurring":
        if not from_quotation and term.quotation_line_no is None:
            return items
        return [item for item in items if term.quotation_line_no is not None and item.line_no == term.quotation_line_no]
    if any(item.recurring for item in items):
        return [item for item in items if not item.recurring]
    return items


async def _draft_lines_for(
    session: AsyncSession, org_id: uuid.UUID, contract: Contract, line: BillingScheduleLine, currency: str,
    term: Optional[ContractPaymentTerm] = None,
) -> list[DraftLine]:
    items = _items_billed_by(
        await _contract_items(session, contract), term, from_quotation=contract.accepted_quotation_id is not None
    )
    total = sum((item.value for item in items), ZERO)
    amount = to_decimal(line.amount)
    offering_ids = {item.offering_id for item in items if item.offering_id}
    offerings = {
        offering.id: offering
        for offering in (await session.execute(
            select(Offering).where(Offering.id.in_(offering_ids), Offering.organization_id == org_id)
        )).scalars().all()
    } if offering_ids else {}

    label = line.description or line.milestone_type.replace("_", " ").title()
    if not items or total <= ZERO:
        return [DraftLine(description=label, offering_id=None, spec=DocumentLineSpec(line_no=1, quantity=Decimal(1), unit_price=amount))]

    drafted: list[DraftLine] = []
    billed = ZERO
    for position, item in enumerate(items, start=1):
        description, offering_id, value, category = item.description, item.offering_id, item.value, item.category
        is_last = position == len(items)
        portion = amount - billed if is_last else round_money(amount * value / total, currency)
        billed += portion
        offering = offerings.get(offering_id) if offering_id else None
        category = category or (offering.tax_category_code if offering else None)
        drafted.append(DraftLine(
            description=f"{label} — {description or (offering.name if offering else 'Contract item')}",
            offering_id=offering_id,
            spec=DocumentLineSpec(
                line_no=position, quantity=Decimal(1), unit_price=portion, category_code=category,
                legacy_rate=None if category else (legacy_rate(offering.gst_code) if offering else None),
                classification_code=offering.sac_code if offering else None,
            ),
        ))
    return drafted


# Who an automatically drafted invoice is "issued by" until a person issues it: no one.
AUTOMATIC_USER_ID = uuid.UUID(int=0)


async def draft_due_fees(session: AsyncSession, today: date, delivery: Optional[DeliveryClient] = None) -> int:
    """Drafts the invoice of every ongoing fee line whose billing day has come, for companies with
    `recurring_fee_drafts` on (the default). Only drafts: a person checks and issues them (Q-R6).
    A line that can't be drafted (no billing address, tax setup) is left billable and tried again.
    A fee worked out from ad spend waits the company's `spend_wait_days` after its period (Q-R22);
    with no spend to bill back its line is marked no_spend (Q-R23)."""
    rows = await session.execute(
        select(BillingScheduleLine, BillingSchedule, ContractPaymentTerm)
        .join(BillingSchedule, BillingSchedule.id == BillingScheduleLine.schedule_id)
        .join(Contract, Contract.id == BillingSchedule.context_id)
        .outerjoin(ContractPaymentTerm, ContractPaymentTerm.id == BillingScheduleLine.payment_term_id)
        .where(
            BillingScheduleLine.milestone_type == "recurring",
            BillingScheduleLine.status == "planned",
            BillingScheduleLine.invoice_id.is_(None),
            BillingScheduleLine.due_date <= today,
            BillingSchedule.status == "active",
            Contract.status.in_(RUNNING_CONTRACTS),
        )
        .order_by(BillingScheduleLine.due_date)
    )
    drafted = 0
    wanted: dict[uuid.UUID, Optional[int]] = {}  # organization -> days to wait for spend; None: no drafts
    for line, schedule, term in rows.all():
        org_id = schedule.organization_id
        if org_id not in wanted:
            settings = await policies.load_settings(session, org_id)
            wanted[org_id] = int(settings.spend_wait_days or 0) if settings.recurring_fee_drafts else None
        wait_days = wanted[org_id]
        if wait_days is None:
            continue
        if is_spend_fee(term) and line.due_date is not None and line.due_date + timedelta(days=wait_days) > today:
            continue
        # A rolled-back attempt expires what it changed: keep the ids, don't read them from the rows.
        line_id, schedule_id = line.id, schedule.id
        try:
            async with session.begin_nested():
                await BillingScheduleService.bill_line(
                    session, org_id, AUTOMATIC_USER_ID, schedule_id, line_id, delivery=delivery
                )
        except NoSpendToBillError:
            # Nothing was changed before this is raised, so the line is still loaded.
            line.status = "no_spend"
            line.version += 1
            continue
        except (RevenueServiceError, FinanceError) as exc:
            logger.warning("Ongoing fee line %s not drafted: %s", line_id, getattr(exc, "code", exc))
            continue
        drafted += 1
    return drafted
