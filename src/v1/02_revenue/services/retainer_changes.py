"""
Changing and ending a retainer (retainer plan B7, Q-R9, Q-R10).

- A fee changed from a date (upgrade or downgrade): the term ends the day before and a new term
  with the new fee runs from that date, so months already billed keep what they were billed and
  only later lines are made again. A period already invoiced on or after the date can't change
  (FEE_ALREADY_BILLED): change it from the day after, or credit the invoice first.
- Skipping one month's fee is cancelling its schedule line (PATCH the line, status cancelled):
  a cancelled period is never made again.
- "End retainer": the contract ends on a date (by default today plus the notice its recurring
  lines were sold with). Lines not yet invoiced after it go, the last part month is billed for its
  days, and Delivery ends the repeating work of its projects on that day. An invoice already sent
  for days after the end is listed, not changed: crediting it is a person's decision.
- A running open-ended retainer gets a yearly "Review the retainer" task on its start anniversary.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Literal, Optional
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ContractNotFoundError, DeliveryServiceUnavailableError, InvalidStateTransitionError, RevenueServiceError
from finance.errors import FinanceConflictError
from finance.money import to_decimal
from models.billing import BillingSchedule, BillingScheduleLine
from models.client import Client
from models.contract import Contract, ContractPaymentTerm
from models.quotation import QuotationItem
from schemas.retainers import BilledAfterEnd, FeeChange, RetainerEnd, RetainerEnded, RetainerEnding
from services.billing_schedule_service import plan_recurring_lines, plan_through
from services.contract_service import ContractService, log_on_timeline
from services.contract_term_sync import queue_contract_terms
from services.delivery_client import DeliveryClient
from services.versioning import check_version

logger = logging.getLogger("revenue.retainers")

RUNNING = ("active",)
NOT_INVOICED = ("planned", "ready", "no_spend")
REVIEW_SUBJECT = "revenue.contract"
REVIEW_ITEM = "retainer_review"


class FeeAlreadyBilledError(FinanceConflictError):
    def __init__(self, billed_through: date) -> None:
        super().__init__(
            "FEE_ALREADY_BILLED",
            f"This fee is invoiced through {billed_through.isoformat()}: change it from "
            f"{(billed_through + timedelta(days=1)).isoformat()} or later, or credit that invoice first.",
            meta={"billed_through": billed_through.isoformat()},
        )


class NotARetainerError(RevenueServiceError):
    def __init__(self, message: str = "This contract has no recurring fee to change or end.") -> None:
        super().__init__(409, "NOT_A_RETAINER", message)


async def _running_contract(session: AsyncSession, org_id: uuid.UUID, contract_id: uuid.UUID, if_match: Optional[str]) -> Contract:
    contract = await session.get(Contract, contract_id)
    if contract is None or contract.organization_id != org_id:
        raise ContractNotFoundError(str(contract_id))
    check_version(if_match, contract.version)
    if contract.status not in RUNNING:
        raise InvalidStateTransitionError(contract.status, "change")
    return contract


async def _recurring_terms(session: AsyncSession, contract_id: uuid.UUID) -> list[ContractPaymentTerm]:
    return list((await session.execute(
        select(ContractPaymentTerm)
        .where(ContractPaymentTerm.contract_id == contract_id, ContractPaymentTerm.trigger_type == "recurring")
        .order_by(ContractPaymentTerm.seq)
    )).scalars().all())


async def _schedule(session: AsyncSession, contract: Contract) -> Optional[BillingSchedule]:
    return await session.scalar(select(BillingSchedule).where(BillingSchedule.context_id == contract.id))


async def _lines(session: AsyncSession, schedule: BillingSchedule, term_ids: list[uuid.UUID]) -> list[BillingScheduleLine]:
    return list((await session.execute(
        select(BillingScheduleLine).where(
            BillingScheduleLine.schedule_id == schedule.id, BillingScheduleLine.payment_term_id.in_(term_ids)
        )
    )).scalars().all())


async def _drop_lines_from(session: AsyncSession, lines: list[BillingScheduleLine], day: date) -> int:
    """Removes the lines not yet invoiced whose period reaches `day` or later, so they are planned
    again (cut to the new dates). A cancelled (skipped) month stays skipped."""
    gone = [line.id for line in lines if line.status in NOT_INVOICED and line.period_end is not None and line.period_end >= day]
    if gone:
        await session.execute(delete(BillingScheduleLine).where(BillingScheduleLine.id.in_(gone)))
    return len(gone)


# --------------------------------------------------------------------------- fee change


async def _carry_skips(
    session: AsyncSession, schedule: BillingSchedule, old_lines: list[BillingScheduleLine],
    new: ContractPaymentTerm, effective_from: date,
) -> None:
    """A month skipped under the old fee stays skipped under the new one."""
    skipped = [
        (line.period_start, line.period_end) for line in old_lines
        if line.status == "cancelled" and line.period_start is not None and line.period_end is not None
        and line.period_end >= effective_from
    ]
    if not skipped:
        return
    for line in await _lines(session, schedule, [new.id]):
        if line.status in NOT_INVOICED and any(start <= line.period_start <= end for start, end in skipped):
            line.status = "cancelled"


async def change_fee(
    session: AsyncSession, org_id: uuid.UUID, contract_id: uuid.UUID, payload: FeeChange,
    if_match: Optional[str], actor_user_id: uuid.UUID, today: Optional[date] = None,
):
    today = today or date.today()
    contract = await _running_contract(session, org_id, contract_id, if_match)
    terms = await _recurring_terms(session, contract.id)
    current = next((t for t in terms if t.seq == payload.payment_term_seq), None)
    if current is None:
        raise NotARetainerError(f"Payment term {payload.payment_term_seq} is not a recurring fee of this contract.")
    starts = max(contract.start_date, current.start_date) if current.start_date else contract.start_date
    ends = min(d for d in (current.end_date, contract.end_date) if d) if (current.end_date or contract.end_date) else None
    if payload.effective_from <= starts or (ends is not None and payload.effective_from > ends):
        raise RevenueServiceError(
            422, "FEE_CHANGE_DATE_INVALID", "The new fee must start after this fee started and before it ends."
        )
    fee_type = current.fee_type or "fixed"
    if fee_type == "fixed" and payload.amount is None:
        raise RevenueServiceError(422, "FEE_CHANGE_INVALID", "A fixed fee needs its new amount.")
    if fee_type == "percent_of_spend" and payload.fee_percent is None and payload.minimum_fee is None:
        raise RevenueServiceError(422, "FEE_CHANGE_INVALID", "Give the new percentage, the new minimum, or both.")
    if fee_type == "spend_rebill":
        raise RevenueServiceError(422, "FEE_CHANGE_INVALID", "Ad spend billed back has no fee to change.")

    schedule = await _schedule(session, contract)
    lines = await _lines(session, schedule, [current.id]) if schedule else []
    invoiced = [line.period_end for line in lines if line.status == "invoiced" and line.period_end is not None]
    billed_through = max(invoiced, default=None)
    if billed_through is not None and billed_through >= payload.effective_from:
        raise FeeAlreadyBilledError(billed_through)

    new = ContractPaymentTerm(
        contract_id=contract.id, seq=max(t.seq for t in terms) + 1 if terms else 1, trigger_type="recurring",
        milestone_code=current.milestone_code, due_offset_days=current.due_offset_days, description=current.description,
        billing_period=current.billing_period, bill_timing=current.bill_timing, prorate=current.prorate,
        quotation_line_no=current.quotation_line_no, fee_type=fee_type,
        amount=to_decimal(payload.amount.amount) if payload.amount else current.amount,
        fee_percent=Decimal(str(payload.fee_percent)) if payload.fee_percent is not None else current.fee_percent,
        minimum_fee=to_decimal(payload.minimum_fee.amount) if payload.minimum_fee else current.minimum_fee,
        start_date=payload.effective_from, end_date=current.end_date,
    )
    # Only fixed fees have `amount`: a fee on spend keeps it empty.
    if fee_type != "fixed":
        new.amount = None
    current.end_date = payload.effective_from - timedelta(days=1)
    session.add(new)
    await session.flush()
    if schedule is not None:
        await _drop_lines_from(session, lines, payload.effective_from)
        await plan_recurring_lines(session, schedule, contract, plan_through(today))
        await _carry_skips(session, schedule, lines, new, payload.effective_from)
    contract.version += 1
    await queue_contract_terms(session, contract, terms=[current, new])
    note = f"Fee changed from {payload.effective_from.isoformat()}" + (f": {payload.reason}" if payload.reason else ".")
    await log_on_timeline(session, contract, actor_user_id, note, "fee_changed")
    await session.flush()
    return await ContractService.get_contract(session, contract.id, org_id)


# --------------------------------------------------------------------------- ending


async def notice_days(session: AsyncSession, contract: Contract) -> Optional[int]:
    """The longest notice its recurring lines were sold with (the quotation's copy of the offering's terms)."""
    if contract.accepted_quotation_id is None:
        return None
    rows = (await session.execute(
        select(QuotationItem.terms).where(QuotationItem.quotation_id == contract.accepted_quotation_id)
    )).scalars().all()
    days = [int(terms["notice_days"]) for terms in rows if isinstance(terms, dict) and terms.get("notice_days")]
    return max(days) if days else None


async def ending(session: AsyncSession, org_id: uuid.UUID, contract_id: uuid.UUID, today: Optional[date] = None) -> RetainerEnding:
    """What "End retainer" would do today: the notice it was sold with and the end that gives."""
    today = today or date.today()
    contract = await session.get(Contract, contract_id)
    if contract is None or contract.organization_id != org_id:
        raise ContractNotFoundError(str(contract_id))
    notice = await notice_days(session, contract)
    suggested = today + timedelta(days=notice) if notice is not None else None
    if suggested is not None and contract.end_date is not None:
        suggested = min(suggested, contract.end_date)
    return RetainerEnding(
        notice_days=notice, suggested_end_date=suggested, end_date=contract.end_date,
        notice_given_on=contract.notice_given_on, end_reason=contract.end_reason,
    )


async def end_retainer(
    session: AsyncSession, org_id: uuid.UUID, contract_id: uuid.UUID, payload: RetainerEnd,
    if_match: Optional[str], actor_user_id: uuid.UUID, today: Optional[date] = None,
) -> RetainerEnded:
    today = today or date.today()
    contract = await _running_contract(session, org_id, contract_id, if_match)
    terms = await _recurring_terms(session, contract.id)
    if not terms:
        raise NotARetainerError()
    notice = await notice_days(session, contract)
    end = payload.end_date or (today + timedelta(days=notice) if notice is not None else None)
    if end is not None and payload.end_date is None and contract.end_date is not None:
        end = min(end, contract.end_date)
    if end is None:
        raise RevenueServiceError(
            422, "END_DATE_REQUIRED", "This retainer was sold with no notice period: give the day it ends."
        )
    if end < max(today, contract.start_date) - timedelta(days=1):
        raise RevenueServiceError(422, "END_DATE_INVALID", "A retainer can end yesterday at the earliest.")
    if contract.end_date is not None and end > contract.end_date:
        raise RevenueServiceError(422, "END_DATE_INVALID", f"This contract already ends on {contract.end_date.isoformat()}.")

    if contract.notice_given_on is not None and contract.end_date == end:
        # Sent again (the Delivery step failed): nothing changes here.
        return RetainerEnded(
            contract=await ContractService.get_contract(session, contract.id, org_id), end_date=end, notice_days=notice,
        )
    contract.end_date = end
    contract.notice_given_on = today
    contract.end_reason = payload.reason
    contract.version += 1
    await queue_contract_terms(session, contract, terms=terms)

    removed = 0
    billed_after: list[BilledAfterEnd] = []
    schedule = await _schedule(session, contract)
    if schedule is not None:
        lines = await _lines(session, schedule, [t.id for t in terms])
        # Everything not invoiced that runs past the end goes; a part last month is made again,
        # cut to the days served.
        removed = await _drop_lines_from(session, lines, end + timedelta(days=1))
        await plan_recurring_lines(session, schedule, contract, plan_through(today))
        billed_after = [
            BilledAfterEnd(line_id=line.id, invoice_id=line.invoice_id, period_start=line.period_start,
                           period_end=line.period_end, amount=float(line.amount))
            for line in lines
            if line.status == "invoiced" and line.period_end is not None and line.period_end > end
        ]
    summary = f"Retainer ends on {end.isoformat()} (notice given {today.isoformat()}): {payload.reason}"
    await log_on_timeline(session, contract, actor_user_id, summary, "retainer_ended")
    await session.flush()
    return RetainerEnded(
        contract=await ContractService.get_contract(session, contract.id, org_id),
        end_date=end,
        notice_days=notice,
        lines_removed=removed,
        billed_after_end=billed_after,
    )


# --------------------------------------------------------------------------- Delivery (outside the transaction)


async def end_project_work(delivery: Optional[DeliveryClient], contract: Contract) -> Literal["done", "failed"]:
    """Delivery ends the repeating work of the contract's projects on its end day, and the
    yearly review. 'done', or 'failed' (shown, with a retry)."""
    if delivery is None or contract.end_date is None:
        return "failed"
    try:
        await delivery.end_contract_work(contract.organization_id, contract.id, contract.end_date)
        await delivery.sync_subject_recurring_rules(
            contract.organization_id, subject_type=REVIEW_SUBJECT, subject_id=contract.id, target_status="ended",
        )
    except (DeliveryServiceUnavailableError, RevenueServiceError):
        logger.warning("Delivery couldn't end the work of contract %s", contract.id)
        return "failed"
    return "done"


async def sync_review_task(delivery: Optional[DeliveryClient], session: AsyncSession, contract: Contract) -> None:
    """A yearly "Review the retainer" task on the start anniversary of a running open-ended
    retainer (Q-R10), for the customer's owner. Best effort: logged when Delivery can't answer."""
    if delivery is None or contract.status not in RUNNING or contract.end_date is not None:
        return
    if not await _recurring_terms(session, contract.id):
        return
    client = await session.get(Client, contract.client_id)
    start = contract.start_date
    day = min(start.day, 28)  # a 29 February start is reviewed on the 28th
    try:
        await delivery.sync_subject_recurring_rules(
            contract.organization_id,
            subject_type=REVIEW_SUBJECT,
            subject_id=contract.id,
            target_status="active",
            owner_user_id=client.owner_user_id if client else None,
            items=[{
                "code": REVIEW_ITEM,
                "title": f"Review the retainer with {client.name if client else 'the customer'} ({contract.contract_no})",
                "rrule": f"FREQ=YEARLY;BYMONTH={start.month};BYMONTHDAY={day};BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "due_in_days": 7,
            }],
            # From the day after the start: the first review is a year on.
            starts_at=datetime.combine(start + timedelta(days=1), time(0, 0), tzinfo=timezone.utc),
        )
    except (DeliveryServiceUnavailableError, RevenueServiceError):
        logger.warning("Yearly review task not synced for contract %s: Delivery unreachable", contract.id)


async def end_review_task(delivery: Optional[DeliveryClient], session: AsyncSession, contract: Contract) -> None:
    """A cancelled retainer is never reviewed: its yearly review stops. Best effort, like the sync."""
    if delivery is None or not await _recurring_terms(session, contract.id):
        return
    try:
        await delivery.sync_subject_recurring_rules(
            contract.organization_id, subject_type=REVIEW_SUBJECT, subject_id=contract.id, target_status="ended",
        )
    except (DeliveryServiceUnavailableError, RevenueServiceError):
        logger.warning("Yearly review task not ended for contract %s: Delivery unreachable", contract.id)
