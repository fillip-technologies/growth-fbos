"""AMC lifecycle transitions and renewal workflow (A8)."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Optional
import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import async_session_factory
from exceptions import (
    AmcChoiceInvalidError,
    AmcPlanNotFoundError,
    InvalidStateTransitionError,
    RevenueServiceError,
)
from finance.errors import FinanceError
from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcCoveredItem, AmcPlan, AmcPlanVersion
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.outbox import Outbox
from models.quotation import Quotation
from models.renewal import Renewal
from schemas.amc import AmcPlanTerms, AmcRenewRequest, AmcResponse
from schemas.common import Money
from schemas.opportunity import OpportunityCreate
from schemas.quotation import QuotationCreate, QuotationItemInput, QuotationWithdrawal
from services.amc_service import (
    PERIOD_MONTHS,
    add_months_preserving_day,
    format_amc_responses,
    get_amc_in_org,
    next_amc_no,
)
from services.contract_service import _next_contract_no
from services.contract_term_sync import queue_contract_terms
from services.opportunity_service import OpportunityService
from services.outbox_tasks import UPSERT_EVENT, queue_linked_task, queue_linked_task_close
from services.quotation_service import WITHDRAWABLE, QuotationService

logger = logging.getLogger("revenue.amc_renewals")

RENEWAL_LINK_EVENT = "revenue.amc.renew"
# Matches service_renewal_reminders.SYSTEM_USER_ID when an unowned record triggers an automated renewal.
SYSTEM_USER_ID = uuid.UUID(int=0)


def _resolve_renewal_owner(amc: Amc, client: Optional[Client]) -> tuple[Optional[uuid.UUID], uuid.UUID]:
    """Return `(user_owner, persisted_owner)`. Never substitutes a customer id for a user id."""
    owner = amc.owner_user_id or (client.owner_user_id if client else None)
    if owner == SYSTEM_USER_ID:
        owner = None
    return owner, owner or SYSTEM_USER_ID


def renewal_link_key(amc_id: uuid.UUID) -> str:
    return f"revenue.amc:{amc_id}:renew"


def _uplifted_price(amc: Amc, uplift_percent: float) -> Decimal:
    uplift = to_decimal(uplift_percent)
    return round_money(
        to_decimal(amc.price) * (Decimal("1") + uplift / Decimal("100")),
        amc.currency,
    )


async def _existing_renewal_task(session: AsyncSession, amc_id: uuid.UUID) -> bool:
    payloads = (
        await session.execute(
            select(Outbox.payload).where(
                Outbox.aggregate_type == "amc",
                Outbox.aggregate_id == amc_id,
                Outbox.event_type == UPSERT_EVENT,
            )
        )
    ).scalars().all()
    key = renewal_link_key(amc_id)
    return any(isinstance(p, dict) and p.get("link_key") == key for p in payloads)


async def _create_renewal_quote(
    session: AsyncSession,
    amc: Amc,
    plan: AmcPlan,
    client: Client,
    terms: AmcPlanTerms,
    owner_id: uuid.UUID,
    actor_user_id: Optional[uuid.UUID],
    renewal_price: Decimal,
    today: date,
) -> uuid.UUID:
    opp = await OpportunityService.create_opportunity(
        session,
        amc.organization_id,
        OpportunityCreate(
            client_id=amc.client_id,
            name=f"Renewal of {amc.amc_no}",
            expected_value=Money(amount=as_float(renewal_price), currency=amc.currency),
            expected_close_date=max(today, amc.end_date),
            owner_user_id=owner_id,
        ),
        actor_user_id=owner_id,
    )
    await QuotationService.create_quotation(
        session,
        amc.organization_id,
        opp.id,
        QuotationCreate(
            name=f"Renewal of {amc.amc_no}"[:120],
            valid_until=max(today + timedelta(days=30), amc.end_date),
            terms=terms.notes,
            items=[
                QuotationItemInput(
                    offering_id=plan.billed_as_offering_id,
                    description=f"Renewal of {amc.amc_no} ({plan.name})",
                    quantity=1.0,
                    unit_price=Money(amount=as_float(renewal_price), currency=amc.currency),
                )
            ],
        ),
        actor_user_id=actor_user_id,
    )
    return opp.id


async def process_amc_renewals(session: AsyncSession, today: Optional[date] = None) -> dict[str, int]:
    """Run daily AMC transitions: scheduled -> active, active -> expiring (+ renewal/task/quote), expiring -> expired."""
    current_day = today or date.today()
    activated = 0
    expiring_marked = 0
    expired_marked = 0

    scheduled_amcs = (
        await session.execute(
            select(Amc).where(Amc.status == "scheduled", Amc.start_date <= current_day)
        )
    ).scalars().all()
    for amc in scheduled_amcs:
        amc_no, amc_id = amc.amc_no, amc.id
        try:
            async with session.begin_nested():
                amc.status = "active"
                amc.version += 1
        except (RevenueServiceError, FinanceError, SQLAlchemyError) as exc:
            session.expire(amc)
            logger.warning("AMC activation failed for %s (%s): %s", amc_no, amc_id, exc)
            continue
        activated += 1

    # Transition previously-expiring AMCs past end_date before marking newly-expiring ones so
    # an active AMC entering its window gets its Renewal/task/quote cleanly first.
    expiring_amcs = (
        await session.execute(
            select(Amc).where(
                Amc.status == "expiring",
                Amc.end_date < current_day,
                Amc.renewed_by_amc_id.is_(None),
            )
        )
    ).scalars().all()
    for amc in expiring_amcs:
        amc_no, amc_id = amc.amc_no, amc.id
        try:
            async with session.begin_nested():
                won_renewal = (
                    await session.execute(
                        select(Renewal.id).where(Renewal.contract_id == amc.amc_contract_id, Renewal.status == "won")
                    )
                ).scalar_one_or_none()
                if won_renewal is None:
                    amc.status = "expired"
                    amc.version += 1
                    expired_marked += 1
        except (RevenueServiceError, FinanceError, SQLAlchemyError) as exc:
            session.expire(amc)
            logger.warning("AMC expiration failed for %s (%s): %s", amc_no, amc_id, exc)

    active_amcs = (
        await session.execute(select(Amc).where(Amc.status == "active"))
    ).scalars().all()
    for amc in active_amcs:
        amc_no, amc_id = amc.amc_no, amc.id
        try:
            terms = AmcPlanTerms.model_validate(amc.terms)
        except ValidationError as exc:
            logger.warning("AMC renewal skipped for %s (%s): stored terms are invalid: %s", amc_no, amc_id, exc)
            continue
        if amc.end_date - timedelta(days=terms.renewal.reminder_days) > current_day:
            continue

        try:
            async with session.begin_nested():
                client = await session.get(Client, amc.client_id)
                plan = await session.get(AmcPlan, amc.plan_id)
                user_owner, persisted_owner = _resolve_renewal_owner(amc, client)

                existing_renewal = (
                    await session.execute(select(Renewal).where(Renewal.contract_id == amc.amc_contract_id))
                ).scalars().first()
                if existing_renewal is None:
                    renewal_price = _uplifted_price(amc, terms.renewal.uplift_percent)
                    opp_id: Optional[uuid.UUID] = None
                    if (
                        terms.renewal.make_quotation
                        and client is not None
                        and client.status != "inactive"
                        and plan is not None
                    ):
                        opp_id = await _create_renewal_quote(
                            session, amc, plan, client, terms, persisted_owner, user_owner, renewal_price, current_day
                        )
                    session.add(
                        Renewal(
                            contract_id=amc.amc_contract_id,
                            new_opportunity_id=opp_id,
                            date=amc.end_date,
                            status="pending",
                            owner_user_id=persisted_owner,
                        )
                    )

                amc.status = "expiring"
                amc.version += 1

                if not await _existing_renewal_task(session, amc.id):
                    due_day = max(current_day, amc.end_date - timedelta(days=7))
                    plan_label = plan.name if plan else "AMC"
                    queue_linked_task(
                        session,
                        amc.organization_id,
                        aggregate_type="amc",
                        aggregate_id=amc.id,
                        link_key=renewal_link_key(amc.id),
                        event_key=RENEWAL_LINK_EVENT,
                        title=f"Renew {amc.amc_no} ({plan_label})",
                        subject_type="revenue.amc",
                        subject_id=amc.id,
                        task_type_code="task",
                        assignee_user_id=user_owner,
                        assignee_rule={"type": "record_owner"},
                        due_at=datetime.combine(due_day, time(17, 0), tzinfo=timezone.utc),
                    )
        except (RevenueServiceError, FinanceError, SQLAlchemyError, ValidationError) as exc:
            session.expire(amc)
            logger.warning("AMC renewal failed for %s (%s): %s", amc_no, amc_id, exc)
            continue
        expiring_marked += 1

    await session.flush()
    return {
        "activated": activated,
        "expiring": expiring_marked,
        "expired": expired_marked,
    }


def _plan_fee_term(
    contract_id: uuid.UUID,
    terms: AmcPlanTerms,
    price: Decimal,
    currency: str,
    quotation_line_no: Optional[int],
) -> ContractPaymentTerm:
    """The AMC contract's single recurring fee: the term price split over the plan's billing period."""
    periods_per_term = terms.term_months // PERIOD_MONTHS[terms.billing_period]
    return ContractPaymentTerm(
        contract_id=contract_id,
        seq=1,
        trigger_type="recurring",
        amount=round_money(price / Decimal(periods_per_term), currency),
        billing_period=terms.billing_period,
        bill_timing=terms.bill_timing,
        prorate=False,
        quotation_line_no=quotation_line_no,
        fee_type="fixed",
        due_offset_days=15,
    )


async def find_pending_renewal_amc(
    session: AsyncSession, org_id: uuid.UUID, opportunity_id: Optional[uuid.UUID]
) -> Optional[Amc]:
    """Return the expiring/active/expired AMC whose pending renewal owns `opportunity_id`."""
    if opportunity_id is None:
        return None
    return (
        await session.execute(
            select(Amc)
            .join(Renewal, Renewal.contract_id == Amc.amc_contract_id)
            .where(
                Amc.organization_id == org_id,
                Renewal.new_opportunity_id == opportunity_id,
                Renewal.status == "pending",
                Amc.renewed_by_amc_id.is_(None),
                Amc.status.in_(("active", "expiring", "expired")),
            )
        )
    ).scalars().first()


async def renew_amc(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    payload: AmcRenewRequest,
    actor_user_id: Optional[uuid.UUID] = None,
    *,
    existing_contract: Optional[Contract] = None,
    quotation_line_no: Optional[int] = None,
) -> AmcResponse:
    """Create the next-term AMC (using `existing_contract` when created from the renewal quote).

    Either way the contract gets one recurring fee term from the plan, so it bills the AMC price once per term,
    split over the plan's billing period. `quotation_line_no` ties that term to the renewal quotation's line.
    """
    old_amc = await get_amc_in_org(session, org_id, amc_id)
    if old_amc.status not in ("active", "expiring", "expired") or old_amc.renewed_by_amc_id is not None:
        raise InvalidStateTransitionError(old_amc.status, "renew")

    if payload.plan_id is not None:
        plan = await session.get(AmcPlan, payload.plan_id)
        if plan is None or plan.organization_id != org_id or plan.status != "active":
            raise AmcPlanNotFoundError(str(payload.plan_id))
    else:
        plan = await session.get(AmcPlan, old_amc.plan_id)
        if plan is None or plan.organization_id != org_id:
            raise AmcPlanNotFoundError(str(old_amc.plan_id))

    plan_version = (
        await session.execute(
            select(AmcPlanVersion).where(
                AmcPlanVersion.plan_id == plan.id,
                AmcPlanVersion.version_no == plan.current_version,
            )
        )
    ).scalar_one()
    new_terms = AmcPlanTerms.model_validate(plan_version.terms)
    old_terms = AmcPlanTerms.model_validate(old_amc.terms)

    new_start = payload.start_date or (
        existing_contract.start_date if existing_contract is not None else old_amc.end_date + timedelta(days=1)
    )
    new_end = add_months_preserving_day(new_start, new_terms.term_months) - timedelta(days=1)

    if payload.price is not None:
        if payload.price.amount < 0:
            raise AmcChoiceInvalidError("AMC price cannot be negative.")
        price_dec = round_money(to_decimal(payload.price.amount), old_amc.currency)
    else:
        price_dec = _uplifted_price(old_amc, old_terms.renewal.uplift_percent)

    if existing_contract is not None:
        new_contract = existing_contract
        if new_contract.end_date is None:
            new_contract.end_date = new_end
        session.add(_plan_fee_term(new_contract.id, new_terms, price_dec, old_amc.currency, quotation_line_no))
    else:
        new_contract = Contract(
            organization_id=org_id,
            client_id=old_amc.client_id,
            accepted_quotation_id=None,
            opportunity_id=None,
            deal_id=None,
            parent_contract_id=None,
            contract_no=await _next_contract_no(session, org_id),
            contract_type="amc",
            status="pending_signature",
            sla_tier=None,
            start_date=new_start,
            end_date=new_end,
            total_value=price_dec,
            currency=old_amc.currency,
            version=1,
        )
        session.add(new_contract)
        await session.flush()

        session.add(
            ContractTerm(
                contract_id=new_contract.id,
                offering_id=plan.billed_as_offering_id,
                description=f"{plan.name} (renewal of {old_amc.amc_no})",
                quantity=1,
                unit_price=price_dec,
                billing_model="recurring",
                billing_frequency=new_terms.billing_period,
            )
        )
        session.add(_plan_fee_term(new_contract.id, new_terms, price_dec, old_amc.currency, None))

    old_amc.status = "renewed"
    old_amc.version += 1
    await queue_contract_terms(session, new_contract)

    new_amc = Amc(
        organization_id=org_id,
        amc_no=await next_amc_no(session, org_id),
        client_id=old_amc.client_id,
        sale_contract_id=old_amc.sale_contract_id,
        quotation_line_no=old_amc.quotation_line_no,
        amc_contract_id=new_contract.id,
        plan_id=plan.id,
        plan_version_no=plan_version.version_no,
        terms=new_terms.model_dump(mode="json"),
        start_date=new_start,
        end_date=new_end,
        price=price_dec,
        currency=old_amc.currency,
        status="pending_signature",
        created_at_onboarding=False,
        previous_amc_id=old_amc.id,
        owner_user_id=old_amc.owner_user_id or actor_user_id,
        attributes=old_amc.attributes,
        version=1,
    )
    session.add(new_amc)
    await session.flush()

    old_amc.renewed_by_amc_id = new_amc.id

    old_items = (
        await session.execute(
            select(AmcCoveredItem).where(
                AmcCoveredItem.organization_id == org_id,
                AmcCoveredItem.amc_id == old_amc.id,
                AmcCoveredItem.removed_on.is_(None),
            )
        )
    ).scalars().all()
    today = date.today()
    for item in old_items:
        session.add(
            AmcCoveredItem(
                organization_id=org_id,
                amc_id=new_amc.id,
                kind=item.kind,
                inventory_device_id=item.inventory_device_id,
                name=item.name,
                serial_no=item.serial_no,
                model=item.model,
                location=item.location,
                added_on=today,
            )
        )

    renewals = (
        await session.execute(select(Renewal).where(Renewal.contract_id == old_amc.amc_contract_id))
    ).scalars().all()
    for renewal in renewals:
        renewal.status = "won"
        if existing_contract is None and renewal.new_opportunity_id is not None:
            open_quotes = (
                await session.execute(
                    select(Quotation).where(
                        Quotation.opportunity_id == renewal.new_opportunity_id,
                        Quotation.status.in_(WITHDRAWABLE),
                    )
                )
            ).scalars().all()
            for open_quote in open_quotes:
                await QuotationService.withdraw_quotation(
                    session,
                    open_quote.id,
                    org_id,
                    QuotationWithdrawal(reason="other", note=f"Renewed directly as {new_amc.amc_no}"),
                    if_match=str(open_quote.version),
                    actor_user_id=actor_user_id,
                )

    queue_linked_task_close(
        session,
        org_id,
        aggregate_type="amc",
        aggregate_id=old_amc.id,
        link_key=renewal_link_key(old_amc.id),
        outcome="renewed",
        actor_user_id=actor_user_id,
        note=f"Renewed as {new_amc.amc_no}",
    )

    await session.flush()
    return (await format_amc_responses(session, [new_amc]))[0]


async def run_once(today: Optional[date] = None) -> dict[str, int]:
    try:
        async with async_session_factory() as session:
            counts = await process_amc_renewals(session, today=today)
            await session.commit()
            return counts
    except (SQLAlchemyError, RevenueServiceError, FinanceError) as exc:
        logger.warning("AMC renewal sweep skipped: %s", exc)
        return {"activated": 0, "expiring": 0, "expired": 0}


async def run_loop(interval_seconds: int) -> None:
    while True:
        counts = await run_once()
        if any(counts.values()):
            logger.info("AMC renewal sweep: %s", counts)
        await asyncio.sleep(interval_seconds)


def _report_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("AMC renewal loop stopped", exc_info=task.exception())


def start_loop(interval_seconds: int) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run_loop(interval_seconds))
    task.add_done_callback(_report_stopped)
    return task
