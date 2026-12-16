"""Customer AMC creation at onboarding, Add-AMC later, activation/cancellation hooks, and formatting."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcAlreadyBilledError,
    AmcAlreadyExistsError,
    AmcChoiceInvalidError,
    AmcChoiceMissingError,
    AmcDeviceAlreadyCoveredError,
    AmcNotFoundError,
    AmcPlanNotOfferedError,
    AmcRequiredError,
    ContractPaymentReadyError,
    InvalidStateTransitionError,
    PreconditionRequiredError,
    VersionConflictError,
)
from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcCoveredItem, AmcDecline, AmcPlan, AmcPlanVersion, OfferingAmcOption
from models.billing import BillingSchedule, BillingScheduleLine
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.invoice import Invoice
from models.offering import Offering
from models.opportunity import Opportunity
from models.quotation import Quotation, QuotationItem
from models.renewal import Renewal
from schemas.amc import (
    AmcAddRequest,
    AmcChoice,
    AmcCoveredItemCreate,
    AmcCoveredItemResponse,
    AmcCoveredItemUpdate,
    AmcDeclineOfferingRef,
    AmcDeclineResponse,
    AmcPlanRef,
    AmcPlanTerms,
    AmcResponse,
    AmcStatus,
    AmcSummary,
    AmcUpdate,
)
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.contract import ContractAmcOf, ContractAmcSummary
from schemas.opportunity import ClientRef
from services.amc_plans import PERIOD_MONTHS, add_months_preserving_day, quote_amc
from services.amc_usage import usage_warning_map
from services.billing_schedule_service import replan_schedule, skipped_periods

NextContractNoFn = Callable[[AsyncSession, uuid.UUID], Awaitable[str]]
LogTimelineFn = Callable[[AsyncSession, Contract, Optional[uuid.UUID], str, str], Awaitable[None]]
ActivateContractFn = Callable[[AsyncSession, Contract, Optional[uuid.UUID]], Awaitable[None]]


async def next_amc_no(session: AsyncSession, org_id: uuid.UUID) -> str:
    current_year = datetime.now(timezone.utc).year
    count = (
        await session.execute(select(func.count(Amc.id)).where(Amc.organization_id == org_id))
    ).scalar_one() or 0
    seq = count + 1
    while True:
        candidate = f"AMC-{current_year}-{seq:04d}"
        exists = (
            await session.execute(
                select(Amc.id).where(Amc.organization_id == org_id, Amc.amc_no == candidate).limit(1)
            )
        ).first()
        if exists is None:
            return candidate
        seq += 1


async def _sale_owner_id(
    session: AsyncSession, sale_contract: Contract, actor_user_id: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    if sale_contract.opportunity_id is not None:
        opp = await session.get(Opportunity, sale_contract.opportunity_id)
        if opp is not None and opp.owner_user_id is not None:
            return opp.owner_user_id
    return actor_user_id


async def validate_onboarding_choices(
    session: AsyncSession,
    org_id: uuid.UUID,
    quoted_items: list[QuotationItem],
    choices: list[AmcChoice],
) -> dict[str, Any]:
    offering_ids = list({qi.offering_id for qi in quoted_items})
    offerings = {
        o.id: o
        for o in (
            await session.execute(
                select(Offering).where(Offering.id.in_(offering_ids), Offering.organization_id == org_id)
            )
        )
        .scalars()
        .all()
    } if offering_ids else {}

    items_by_line = {qi.line_no: qi for qi in quoted_items}
    required_lines = {
        qi.line_no
        for qi in quoted_items
        if qi.offering_id in offerings and (offerings[qi.offering_id].amc_requirement or "none") != "none"
    }

    seen_lines: set[int] = set()
    for choice in choices:
        if choice.quotation_line_no in seen_lines:
            raise AmcChoiceInvalidError(
                f"Duplicate AMC choice for line {choice.quotation_line_no}.",
                quotation_line_no=choice.quotation_line_no,
            )
        seen_lines.add(choice.quotation_line_no)
        if choice.quotation_line_no not in required_lines:
            raise AmcChoiceInvalidError(
                f"Line {choice.quotation_line_no} does not carry AMC options.",
                quotation_line_no=choice.quotation_line_no,
            )
        if (choice.plan_id is not None) == choice.declined:
            raise AmcChoiceInvalidError(
                "Choose an AMC plan or mark the line declined, not both or neither.",
                quotation_line_no=choice.quotation_line_no,
            )
        if choice.price is not None and choice.price.amount < 0:
            raise AmcChoiceInvalidError(
                "AMC price cannot be negative.",
                quotation_line_no=choice.quotation_line_no,
            )
        if choice.declined and (choice.start_date is not None or choice.price is not None):
            raise AmcChoiceInvalidError(
                "A declined AMC cannot specify a start date or price.",
                quotation_line_no=choice.quotation_line_no,
            )

    missing = sorted(required_lines - seen_lines)
    if missing:
        raise AmcChoiceMissingError(missing)

    offered_offering_ids = [
        offerings[items_by_line[line_no].offering_id].id for line_no in required_lines
    ]
    offered_rows = (
        await session.execute(
            select(OfferingAmcOption, AmcPlan, AmcPlanVersion)
            .join(AmcPlan, AmcPlan.id == OfferingAmcOption.amc_plan_id)
            .join(
                AmcPlanVersion,
                (AmcPlanVersion.plan_id == AmcPlan.id)
                & (AmcPlanVersion.version_no == AmcPlan.current_version),
            )
            .where(
                OfferingAmcOption.offering_id.in_(offered_offering_ids),
                AmcPlan.organization_id == org_id,
                AmcPlan.status == "active",
            )
        )
    ).all() if offered_offering_ids else []

    active_options_by_offering: dict[uuid.UUID, dict[uuid.UUID, tuple[AmcPlan, AmcPlanVersion]]] = {}
    for opt, plan, ver in offered_rows:
        active_options_by_offering.setdefault(opt.offering_id, {})[plan.id] = (plan, ver)

    for choice in choices:
        qi = items_by_line[choice.quotation_line_no]
        offering = offerings[qi.offering_id]
        if choice.declined:
            if offering.amc_requirement == "required":
                raise AmcRequiredError(choice.quotation_line_no)
        else:
            assert choice.plan_id is not None
            if choice.plan_id not in active_options_by_offering.get(offering.id, {}):
                raise AmcPlanNotOfferedError(choice.plan_id, choice.quotation_line_no)

    return {
        "items_by_line": items_by_line,
        "offerings": offerings,
        "active_options_by_offering": active_options_by_offering,
    }


async def _create_amc_records(
    session: AsyncSession,
    org_id: uuid.UUID,
    sale_contract: Contract,
    quoted_item: QuotationItem,
    offering: Offering,
    plan: AmcPlan,
    plan_version: AmcPlanVersion,
    *,
    start_date_override: Optional[date],
    price_override: Optional[Money],
    created_at_onboarding: bool,
    owner_user_id: Optional[uuid.UUID],
    actor_user_id: Optional[uuid.UUID],
    next_contract_no_fn: NextContractNoFn,
    log_fn: LogTimelineFn,
) -> Amc:
    terms = AmcPlanTerms.model_validate(plan_version.terms)
    default_price, amc_start, amc_end = quote_amc(
        terms, quoted_item, sale_contract.start_date, sale_contract.currency
    )
    if start_date_override is not None:
        amc_start = start_date_override
        amc_end = add_months_preserving_day(amc_start, terms.term_months) - timedelta(days=1)

    price_dec = (
        round_money(to_decimal(price_override.amount), sale_contract.currency)
        if price_override is not None
        else default_price
    )

    amc_contract = Contract(
        organization_id=org_id,
        client_id=sale_contract.client_id,
        accepted_quotation_id=None,
        opportunity_id=None,
        deal_id=None,
        parent_contract_id=None,
        contract_no=await next_contract_no_fn(session, org_id),
        contract_type="amc",
        status="pending_signature",
        sla_tier=None,
        customer_po_number=sale_contract.customer_po_number,
        customer_po_date=sale_contract.customer_po_date,
        start_date=amc_start,
        end_date=amc_end,
        total_value=price_dec,
        currency=sale_contract.currency,
        version=1,
    )
    session.add(amc_contract)
    await session.flush()

    qty_dec = to_decimal(quoted_item.quantity)
    qty_label = str(int(qty_dec)) if qty_dec == int(qty_dec) else f"{float(qty_dec):g}"
    line_desc = (quoted_item.description or offering.name).strip()
    session.add(
        ContractTerm(
            contract_id=amc_contract.id,
            offering_id=plan.billed_as_offering_id,
            description=f"{plan.name} for {line_desc} × {qty_label}",
            quantity=1,
            unit_price=price_dec,
            billing_model="recurring",
            billing_frequency=terms.billing_period,
        )
    )

    periods_per_term = terms.term_months // PERIOD_MONTHS[terms.billing_period]
    period_amount = round_money(price_dec / Decimal(periods_per_term), sale_contract.currency)
    session.add(
        ContractPaymentTerm(
            contract_id=amc_contract.id,
            seq=1,
            trigger_type="recurring",
            amount=period_amount,
            billing_period=terms.billing_period,
            bill_timing=terms.bill_timing,
            prorate=False,
            quotation_line_no=None,
            fee_type="fixed",
            due_offset_days=15,
        )
    )

    amc = Amc(
        organization_id=org_id,
        amc_no=await next_amc_no(session, org_id),
        client_id=sale_contract.client_id,
        sale_contract_id=sale_contract.id,
        quotation_line_no=quoted_item.line_no,
        amc_contract_id=amc_contract.id,
        plan_id=plan.id,
        plan_version_no=plan_version.version_no,
        terms=terms.model_dump(mode="json"),
        start_date=amc_start,
        end_date=amc_end,
        price=price_dec,
        currency=sale_contract.currency,
        status="pending_signature",
        created_at_onboarding=created_at_onboarding,
        owner_user_id=owner_user_id,
        version=1,
    )
    session.add(amc)
    await session.flush()

    today = date.today()
    if terms.covers in ("devices", "other"):
        count = max(1, min(int(qty_dec), 500))
        session.add_all(
            [
                AmcCoveredItem(
                    organization_id=org_id,
                    amc_id=amc.id,
                    kind="item",
                    name=f"{offering.name} #{idx}"[:160],
                    added_on=today,
                )
                for idx in range(1, count + 1)
            ]
        )
    else:
        item_kind = "site" if terms.covers == "sites" else "item"
        session.add(
            AmcCoveredItem(
                organization_id=org_id,
                amc_id=amc.id,
                kind=item_kind,
                name=line_desc[:160],
                added_on=today,
            )
        )
    await session.flush()

    await log_fn(
        session,
        sale_contract,
        actor_user_id,
        f"AMC {amc.amc_no} ({plan.name}) added for line {quoted_item.line_no}.",
        "amc_added",
    )
    return amc


async def create_from_onboarding(
    session: AsyncSession,
    org_id: uuid.UUID,
    sale_contract: Contract,
    quote: Quotation,
    quoted_items: list[QuotationItem],
    choices: list[AmcChoice],
    actor_user_id: Optional[uuid.UUID],
    *,
    validated: dict[str, Any],
    next_contract_no_fn: NextContractNoFn,
    log_fn: LogTimelineFn,
) -> list[Amc]:
    if not choices:
        return []

    items_by_line: dict[int, QuotationItem] = validated["items_by_line"]
    offerings: dict[uuid.UUID, Offering] = validated["offerings"]
    active_options_by_offering = validated["active_options_by_offering"]
    owner_user_id = await _sale_owner_id(session, sale_contract, actor_user_id)
    today = date.today()
    created: list[Amc] = []

    for choice in sorted(choices, key=lambda c: c.quotation_line_no):
        qi = items_by_line[choice.quotation_line_no]
        offering = offerings[qi.offering_id]
        if choice.declined:
            session.add(
                AmcDecline(
                    organization_id=org_id,
                    client_id=sale_contract.client_id,
                    sale_contract_id=sale_contract.id,
                    quotation_line_no=qi.line_no,
                    offering_id=offering.id,
                    declined_on=today,
                    declined_by=actor_user_id,
                    reason=(choice.decline_reason or "").strip() or None,
                )
            )
            await session.flush()
            await log_fn(
                session,
                sale_contract,
                actor_user_id,
                f"No AMC for line {qi.line_no}.",
                "amc_declined",
            )
            continue

        assert choice.plan_id is not None
        plan, plan_version = active_options_by_offering[offering.id][choice.plan_id]
        amc = await _create_amc_records(
            session,
            org_id,
            sale_contract,
            qi,
            offering,
            plan,
            plan_version,
            start_date_override=choice.start_date,
            price_override=choice.price,
            created_at_onboarding=True,
            owner_user_id=owner_user_id,
            actor_user_id=actor_user_id,
            next_contract_no_fn=next_contract_no_fn,
            log_fn=log_fn,
        )
        created.append(amc)
    return created


async def on_contract_activated(
    session: AsyncSession,
    contract: Contract,
    actor_user_id: Optional[uuid.UUID],
    activate_contract_fn: ActivateContractFn,
) -> None:
    today = date.today()
    if contract.contract_type == "amc":
        amc = (
            await session.execute(select(Amc).where(Amc.amc_contract_id == contract.id))
        ).scalars().first()
        if amc is not None and amc.status == "pending_signature":
            amc.status = "scheduled" if amc.start_date > today else "active"
            amc.version += 1
            await session.flush()
        return

    rows = (
        await session.execute(
            select(Amc, Contract)
            .join(Contract, Contract.id == Amc.amc_contract_id)
            .where(
                Amc.sale_contract_id == contract.id,
                Amc.created_at_onboarding.is_(True),
                Contract.status == "pending_signature",
            )
        )
    ).all()
    for amc, amc_contract in rows:
        amc_contract.signed_document_id = contract.signed_document_id
        amc_contract.signed_at = contract.signed_at
        await activate_contract_fn(session, amc_contract, actor_user_id)
        amc.status = "scheduled" if amc.start_date > today else "active"
        amc.version += 1
    if rows:
        await session.flush()


async def _reopen_renewed_amc(session: AsyncSession, cancelled: Amc) -> None:
    """A renewal cancelled by mistake hands the renewal back to the AMC it renewed, so that can be renewed again."""
    if cancelled.previous_amc_id is None:
        return
    previous = await session.get(Amc, cancelled.previous_amc_id)
    if previous is None or previous.renewed_by_amc_id != cancelled.id:
        return
    previous.renewed_by_amc_id = None
    if previous.status == "renewed":
        previous.status = "expired" if previous.end_date < date.today() else "expiring"
    previous.version += 1
    renewals = (
        await session.execute(
            select(Renewal).where(Renewal.contract_id == previous.amc_contract_id, Renewal.status == "won")
        )
    ).scalars().all()
    for renewal in renewals:
        renewal.status = "pending"


async def on_contract_cancelled(
    session: AsyncSession,
    contract: Contract,
    reason: str,
    actor_user_id: Optional[uuid.UUID],
    cancel_single_fn: Callable[[AsyncSession, Contract, str, Optional[uuid.UUID]], Awaitable[None]],
) -> None:
    if contract.contract_type == "amc":
        amc = (
            await session.execute(select(Amc).where(Amc.amc_contract_id == contract.id))
        ).scalars().first()
        if amc is not None and amc.status != "cancelled":
            amc.status = "cancelled"
            amc.version += 1
            await _reopen_renewed_amc(session, amc)
            await session.flush()
        return

    rows = (
        await session.execute(
            select(Amc, Contract)
            .join(Contract, Contract.id == Amc.amc_contract_id)
            .where(
                Amc.sale_contract_id == contract.id,
                Contract.status.in_(("draft", "pending_signature")),
            )
        )
    ).all()
    for amc, amc_contract in rows:
        await cancel_single_fn(session, amc_contract, reason, actor_user_id)
        amc.status = "cancelled"
        amc.version += 1
    if rows:
        await session.flush()


async def add_amc_to_contract(
    session: AsyncSession,
    org_id: uuid.UUID,
    sale_contract: Contract,
    payload: AmcAddRequest,
    actor_user_id: Optional[uuid.UUID],
    *,
    next_contract_no_fn: NextContractNoFn,
    log_fn: LogTimelineFn,
) -> AmcResponse:
    if sale_contract.contract_type == "amc" or sale_contract.accepted_quotation_id is None:
        raise AmcChoiceInvalidError("AMCs can only be added to a quoted sale contract.")
    if sale_contract.status not in ("pending_signature", "active"):
        raise InvalidStateTransitionError(sale_contract.status, "add_amc")
    if payload.price is not None and payload.price.amount < 0:
        raise AmcChoiceInvalidError("AMC price cannot be negative.", quotation_line_no=payload.quotation_line_no)

    quoted_item = (
        await session.execute(
            select(QuotationItem).where(
                QuotationItem.quotation_id == sale_contract.accepted_quotation_id,
                QuotationItem.line_no == payload.quotation_line_no,
            )
        )
    ).scalars().first()
    if quoted_item is None:
        raise AmcChoiceInvalidError(
            f"Quotation line {payload.quotation_line_no} was not found on this contract.",
            quotation_line_no=payload.quotation_line_no,
        )
    offering = await session.get(Offering, quoted_item.offering_id)
    if offering is None or (offering.amc_requirement or "none") == "none":
        raise AmcChoiceInvalidError(
            f"Line {payload.quotation_line_no} does not carry AMC options.",
            quotation_line_no=payload.quotation_line_no,
        )

    existing = (
        await session.execute(
            select(Amc).where(
                Amc.sale_contract_id == sale_contract.id,
                Amc.quotation_line_no == payload.quotation_line_no,
                Amc.status != "cancelled",
            )
        )
    ).scalars().first()
    if existing is not None:
        raise AmcAlreadyExistsError(payload.quotation_line_no, existing.amc_no)

    opt_row = (
        await session.execute(
            select(OfferingAmcOption, AmcPlan, AmcPlanVersion)
            .join(AmcPlan, AmcPlan.id == OfferingAmcOption.amc_plan_id)
            .join(
                AmcPlanVersion,
                (AmcPlanVersion.plan_id == AmcPlan.id)
                & (AmcPlanVersion.version_no == AmcPlan.current_version),
            )
            .where(
                OfferingAmcOption.offering_id == offering.id,
                AmcPlan.id == payload.plan_id,
                AmcPlan.organization_id == org_id,
                AmcPlan.status == "active",
            )
        )
    ).first()
    if opt_row is None:
        raise AmcPlanNotOfferedError(payload.plan_id, payload.quotation_line_no)
    _, plan, plan_version = opt_row

    owner_user_id = await _sale_owner_id(session, sale_contract, actor_user_id)
    amc = await _create_amc_records(
        session,
        org_id,
        sale_contract,
        quoted_item,
        offering,
        plan,
        plan_version,
        start_date_override=payload.start_date,
        price_override=payload.price,
        created_at_onboarding=False,
        owner_user_id=owner_user_id,
        actor_user_id=actor_user_id,
        next_contract_no_fn=next_contract_no_fn,
        log_fn=log_fn,
    )

    declines = (
        await session.execute(
            select(AmcDecline).where(
                AmcDecline.sale_contract_id == sale_contract.id,
                AmcDecline.quotation_line_no == payload.quotation_line_no,
                AmcDecline.converted_amc_id.is_(None),
            )
        )
    ).scalars().all()
    for decline in declines:
        decline.converted_amc_id = amc.id
    await session.flush()

    return (await format_amc_responses(session, [amc]))[0]


async def contract_amc_context(
    session: AsyncSession, contract: Contract
) -> tuple[list[ContractAmcSummary], Optional[ContractAmcOf]]:
    if contract.contract_type == "amc":
        row = (
            await session.execute(select(Amc).where(Amc.amc_contract_id == contract.id))
        ).scalars().first()
        if row is None:
            return [], None
        return [], ContractAmcOf(amc_id=row.id, amc_no=row.amc_no, sale_contract_id=row.sale_contract_id)

    rows = (
        await session.execute(
            select(Amc, AmcPlan, Contract)
            .join(AmcPlan, AmcPlan.id == Amc.plan_id)
            .join(Contract, Contract.id == Amc.amc_contract_id)
            .where(Amc.sale_contract_id == contract.id)
            .order_by(Amc.quotation_line_no.asc(), Amc.amc_no.asc())
        )
    ).all()
    summaries = [
        ContractAmcSummary(
            id=amc.id,
            amc_no=amc.amc_no,
            plan_name=plan.name,
            status=amc.status,
            start_date=amc.start_date,
            end_date=amc.end_date,
            price=Money(amount=as_float(to_decimal(amc.price)), currency=amc.currency),
            amc_contract_id=amc.amc_contract_id,
            amc_contract_no=amc_contract.contract_no,
            quotation_line_no=amc.quotation_line_no,
        )
        for amc, plan, amc_contract in rows
    ]
    return summaries, None


async def format_amc_responses(session: AsyncSession, amcs: list[Amc]) -> list[AmcResponse]:
    if not amcs:
        return []
    amc_ids = [a.id for a in amcs]
    client_ids = {a.client_id for a in amcs}
    plan_ids = {a.plan_id for a in amcs}
    contract_ids = {a.amc_contract_id for a in amcs} | {a.sale_contract_id for a in amcs if a.sale_contract_id}

    clients = {
        c.id: c for c in (await session.execute(select(Client).where(Client.id.in_(client_ids)))).scalars().all()
    }
    plans = {
        p.id: p for p in (await session.execute(select(AmcPlan).where(AmcPlan.id.in_(plan_ids)))).scalars().all()
    }
    contracts = {
        c.id: c for c in (await session.execute(select(Contract).where(Contract.id.in_(contract_ids)))).scalars().all()
    }
    item_counts = {
        amc_id: int(count)
        for amc_id, count in (
            await session.execute(
                select(AmcCoveredItem.amc_id, func.count(AmcCoveredItem.id))
                .where(AmcCoveredItem.amc_id.in_(amc_ids), AmcCoveredItem.removed_on.is_(None))
                .group_by(AmcCoveredItem.amc_id)
            )
        ).all()
    }
    warnings = await usage_warning_map(session, amcs)
    amc_contract_ids = [a.amc_contract_id for a in amcs]
    renewals_by_contract: dict[uuid.UUID, Renewal] = {}
    for ren in (
        await session.execute(select(Renewal).where(Renewal.contract_id.in_(amc_contract_ids)))
    ).scalars().all():
        renewals_by_contract.setdefault(ren.contract_id, ren)
    renewal_opp_ids = {ren.new_opportunity_id for ren in renewals_by_contract.values() if ren.new_opportunity_id}
    renewal_quotes_by_opp: dict[uuid.UUID, Quotation] = {}
    if renewal_opp_ids:
        quote_rows = (
            await session.execute(
                select(Quotation)
                .where(Quotation.opportunity_id.in_(renewal_opp_ids), Quotation.status != "withdrawn")
                .order_by(Quotation.is_main.desc(), Quotation.revision_no.desc(), Quotation.created_at.desc())
            )
        ).scalars().all()
        for q in quote_rows:
            renewal_quotes_by_opp.setdefault(q.opportunity_id, q)

    out: list[AmcResponse] = []
    for amc in amcs:
        client = clients[amc.client_id]
        plan = plans[amc.plan_id]
        amc_contract = contracts[amc.amc_contract_id]
        sale_contract = contracts.get(amc.sale_contract_id) if amc.sale_contract_id else None
        renewal = renewals_by_contract.get(amc.amc_contract_id)
        ren_quote = (
            renewal_quotes_by_opp.get(renewal.new_opportunity_id)
            if renewal is not None and renewal.new_opportunity_id is not None
            else None
        )
        out.append(
            AmcResponse(
                id=amc.id,
                amc_no=amc.amc_no,
                client=ClientRef(id=client.id, name=client.name),
                plan=AmcPlanRef(id=plan.id, code=plan.code, name=plan.name),
                status=amc.status,  # type: ignore[arg-type]
                start_date=amc.start_date,
                end_date=amc.end_date,
                price=Money(amount=as_float(to_decimal(amc.price)), currency=amc.currency),
                currency=amc.currency,
                amc_contract_id=amc.amc_contract_id,
                amc_contract_no=amc_contract.contract_no,
                sale_contract_id=amc.sale_contract_id,
                sale_contract_no=sale_contract.contract_no if sale_contract else None,
                owner_user_id=amc.owner_user_id,
                covered_items=item_counts.get(amc.id, 0),
                usage_warning=warnings.get(amc.id, False),
                terms=AmcPlanTerms.model_validate(amc.terms),
                plan_version_no=amc.plan_version_no,
                quotation_line_no=amc.quotation_line_no,
                previous_amc_id=amc.previous_amc_id,
                renewed_by_amc_id=amc.renewed_by_amc_id,
                renewal_opportunity_id=renewal.new_opportunity_id if renewal else None,
                renewal_quotation_id=ren_quote.id if ren_quote else None,
                renewal_quotation_no=ren_quote.quote_no if ren_quote else None,
                attributes=amc.attributes,
                version=amc.version,
            )
        )
    return out


def _check_amc_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    cleaned = if_match.strip().strip('"').replace("W/", "")
    if not cleaned.isdigit() or int(cleaned) != current_version:
        raise VersionConflictError(current_version)


async def get_amc_in_org(session: AsyncSession, org_id: uuid.UUID, amc_id: uuid.UUID) -> Amc:
    amc = await session.get(Amc, amc_id)
    if amc is None or amc.organization_id != org_id:
        raise AmcNotFoundError(str(amc_id))
    return amc


async def _ensure_amc_not_billed(session: AsyncSession, org_id: uuid.UUID, amc_contract_id: uuid.UUID) -> None:
    invoice_id = await session.scalar(
        select(Invoice.id)
        .where(
            Invoice.organization_id == org_id,
            Invoice.contract_id == amc_contract_id,
            Invoice.doc_type.in_(("tax_invoice", "debit_note")),
            Invoice.status != "cancelled",
        )
        .limit(1)
    )
    if invoice_id is None:
        billed_line = (
            await session.execute(
                select(BillingScheduleLine.invoice_id)
                .join(BillingSchedule, BillingSchedule.id == BillingScheduleLine.schedule_id)
                .where(
                    BillingSchedule.context_id == amc_contract_id,
                    BillingScheduleLine.status == "invoiced",
                )
                .limit(1)
            )
        ).first()
        if billed_line is None:
            return
        invoice_id = billed_line[0]
    raise AmcAlreadyBilledError(invoice_id)


async def _ensure_device_not_covered(
    session: AsyncSession,
    org_id: uuid.UUID,
    inventory_device_id: uuid.UUID,
    *,
    exclude_item_id: Optional[uuid.UUID] = None,
) -> None:
    query = (
        select(Amc.amc_no)
        .join(AmcCoveredItem, AmcCoveredItem.amc_id == Amc.id)
        .where(
            Amc.organization_id == org_id,
            Amc.status.in_(("pending_signature", "scheduled", "active", "expiring")),
            AmcCoveredItem.inventory_device_id == inventory_device_id,
            AmcCoveredItem.removed_on.is_(None),
        )
    )
    if exclude_item_id is not None:
        query = query.where(AmcCoveredItem.id != exclude_item_id)
    row = (await session.execute(query.limit(1))).first()
    if row is not None:
        raise AmcDeviceAlreadyCoveredError(row[0])


async def list_amcs(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    client_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    plan_id: Optional[uuid.UUID] = None,
    ending_within_days: Optional[int] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[AmcSummary]:
    query = (
        select(Amc)
        .join(Client, Client.id == Amc.client_id)
        .join(AmcPlan, AmcPlan.id == Amc.plan_id)
        .where(Amc.organization_id == org_id)
    )
    if client_id is not None:
        query = query.where(Amc.client_id == client_id)
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if len(statuses) == 1:
            query = query.where(Amc.status == statuses[0])
        elif statuses:
            query = query.where(Amc.status.in_(statuses))
    if plan_id is not None:
        query = query.where(Amc.plan_id == plan_id)
    if ending_within_days is not None:
        today = date.today()
        cutoff = today + timedelta(days=ending_within_days)
        query = query.where(
            Amc.status.in_(("scheduled", "active", "expiring")),
            Amc.end_date >= today,
            Amc.end_date <= cutoff,
        )
    if q and q.strip():
        needle = f"%{q.strip()}%"
        query = query.where(
            or_(
                Amc.amc_no.ilike(needle),
                Client.name.ilike(needle),
                AmcPlan.name.ilike(needle),
            )
        )
    if cursor:
        last_no = decode_cursor(cursor).get("last_amc_no")
        if last_no:
            query = query.where(Amc.amc_no > last_no)

    rows = list(
        (await session.execute(query.order_by(Amc.amc_no.asc(), Amc.id.asc()).limit(limit + 1)))
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    data_rows = rows[:limit]
    next_cursor = encode_cursor({"last_amc_no": data_rows[-1].amc_no}) if has_more and data_rows else None
    formatted = await format_amc_responses(session, data_rows)
    return PageResponse(
        data=[AmcSummary.model_validate(item.model_dump()) for item in formatted],
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )


async def get_amc(session: AsyncSession, org_id: uuid.UUID, amc_id: uuid.UUID) -> AmcResponse:
    amc = await get_amc_in_org(session, org_id, amc_id)
    return (await format_amc_responses(session, [amc]))[0]


async def update_amc(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    payload: AmcUpdate,
    if_match: Optional[str],
) -> AmcResponse:
    amc = await get_amc_in_org(session, org_id, amc_id)
    _check_amc_if_match(if_match, amc.version)
    fields = payload.model_fields_set

    if "start_date" in fields and payload.start_date is None:
        raise AmcChoiceInvalidError("start_date cannot be null.")
    if "price" in fields:
        if payload.price is None:
            raise AmcChoiceInvalidError("price cannot be null.")
        if payload.price.amount < 0:
            raise AmcChoiceInvalidError("price cannot be negative.")

    dates_or_price_changed = (
        ("start_date" in fields and payload.start_date != amc.start_date)
        or ("price" in fields and round_money(to_decimal(payload.price.amount), amc.currency) != to_decimal(amc.price))
    )
    if dates_or_price_changed:
        await _ensure_amc_not_billed(session, org_id, amc.amc_contract_id)
        amc_contract = await session.get(Contract, amc.amc_contract_id)
        assert amc_contract is not None
        schedule = (
            await session.execute(select(BillingSchedule).where(BillingSchedule.context_id == amc_contract.id))
        ).scalars().first()
        if schedule is not None:
            ready = [
                line.id
                for line in (
                    await session.execute(
                        select(BillingScheduleLine).where(
                            BillingScheduleLine.schedule_id == schedule.id,
                            BillingScheduleLine.status == "ready",
                        )
                    )
                )
                .scalars()
                .all()
            ]
            if ready:
                raise ContractPaymentReadyError(ready)

        terms = AmcPlanTerms.model_validate(amc.terms)
        if "start_date" in fields and payload.start_date is not None:
            amc.start_date = payload.start_date
            amc.end_date = add_months_preserving_day(amc.start_date, terms.term_months) - timedelta(days=1)
        if "price" in fields and payload.price is not None:
            amc.price = round_money(to_decimal(payload.price.amount), amc.currency)

        amc_contract.start_date = amc.start_date
        amc_contract.end_date = amc.end_date
        amc_contract.total_value = amc.price
        amc_contract.version += 1

        contract_terms = (
            await session.execute(select(ContractTerm).where(ContractTerm.contract_id == amc_contract.id))
        ).scalars().all()
        for ct in contract_terms:
            ct.unit_price = amc.price

        periods_per_term = terms.term_months // PERIOD_MONTHS[terms.billing_period]
        period_amount = round_money(to_decimal(amc.price) / Decimal(periods_per_term), amc.currency)
        payment_terms = (
            await session.execute(select(ContractPaymentTerm).where(ContractPaymentTerm.contract_id == amc_contract.id))
        ).scalars().all()
        for pt in payment_terms:
            pt.amount = period_amount

        if amc_contract.status == "active" and amc.status in ("active", "scheduled"):
            amc.status = "scheduled" if amc.start_date > date.today() else "active"

        await session.flush()
        if schedule is not None:
            schedule.basis_amount = amc.price
            skipped = await skipped_periods(session, schedule)
            await replan_schedule(session, schedule, amc_contract, skipped)

    if "owner_user_id" in fields:
        amc.owner_user_id = payload.owner_user_id
    if "attributes" in fields:
        amc.attributes = payload.attributes

    amc.version += 1
    await session.flush()
    return (await format_amc_responses(session, [amc]))[0]


async def list_covered_items(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    *,
    include_removed: bool = False,
) -> list[AmcCoveredItemResponse]:
    await get_amc_in_org(session, org_id, amc_id)
    query = select(AmcCoveredItem).where(
        AmcCoveredItem.organization_id == org_id,
        AmcCoveredItem.amc_id == amc_id,
    )
    if not include_removed:
        query = query.where(AmcCoveredItem.removed_on.is_(None))
    rows = (
        await session.execute(query.order_by(AmcCoveredItem.added_on.asc(), AmcCoveredItem.name.asc()))
    ).scalars().all()
    return [AmcCoveredItemResponse.model_validate(row) for row in rows]


async def add_covered_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    payload: AmcCoveredItemCreate,
) -> AmcCoveredItemResponse:
    await get_amc_in_org(session, org_id, amc_id)
    if payload.inventory_device_id is not None:
        await _ensure_device_not_covered(session, org_id, payload.inventory_device_id)
    item = AmcCoveredItem(
        organization_id=org_id,
        amc_id=amc_id,
        kind=payload.kind,
        inventory_device_id=payload.inventory_device_id,
        name=payload.name.strip(),
        serial_no=(payload.serial_no or "").strip() or None,
        model=(payload.model or "").strip() or None,
        location=(payload.location or "").strip() or None,
        added_on=date.today(),
    )
    session.add(item)
    await session.flush()
    return AmcCoveredItemResponse.model_validate(item)


async def update_covered_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: AmcCoveredItemUpdate,
) -> AmcCoveredItemResponse:
    await get_amc_in_org(session, org_id, amc_id)
    item = await session.get(AmcCoveredItem, item_id)
    if item is None or item.organization_id != org_id or item.amc_id != amc_id:
        raise AmcNotFoundError(str(item_id))

    fields = payload.model_fields_set
    if "inventory_device_id" in fields and payload.inventory_device_id is not None:
        await _ensure_device_not_covered(session, org_id, payload.inventory_device_id, exclude_item_id=item.id)
        item.inventory_device_id = payload.inventory_device_id
    elif "inventory_device_id" in fields and payload.inventory_device_id is None:
        item.inventory_device_id = None

    if "kind" in fields and payload.kind is not None:
        item.kind = payload.kind
    if "name" in fields and payload.name is not None:
        item.name = payload.name.strip()
    if "serial_no" in fields:
        item.serial_no = (payload.serial_no or "").strip() or None
    if "model" in fields:
        item.model = (payload.model or "").strip() or None
    if "location" in fields:
        item.location = (payload.location or "").strip() or None

    await session.flush()
    return AmcCoveredItemResponse.model_validate(item)


async def remove_covered_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    item_id: uuid.UUID,
) -> None:
    await get_amc_in_org(session, org_id, amc_id)
    item = await session.get(AmcCoveredItem, item_id)
    if item is None or item.organization_id != org_id or item.amc_id != amc_id:
        raise AmcNotFoundError(str(item_id))
    if item.removed_on is None:
        item.removed_on = date.today()
        await session.flush()


async def list_declines(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    client_id: Optional[uuid.UUID] = None,
    converted: Optional[bool] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[AmcDeclineResponse]:
    query = select(AmcDecline).where(AmcDecline.organization_id == org_id)
    if client_id is not None:
        query = query.where(AmcDecline.client_id == client_id)
    if converted is False:
        query = query.where(AmcDecline.converted_amc_id.is_(None))
    elif converted is True:
        query = query.where(AmcDecline.converted_amc_id.is_not(None))
    if cursor:
        cursor_data = decode_cursor(cursor)
        last_id = cursor_data.get("last_id")
        last_declined_on = cursor_data.get("declined_on")
        if last_id and last_declined_on:
            last_day = date.fromisoformat(last_declined_on)
            last_uuid = uuid.UUID(last_id)
            query = query.where(
                or_(
                    AmcDecline.declined_on < last_day,
                    (AmcDecline.declined_on == last_day) & (AmcDecline.id > last_uuid),
                )
            )
        elif last_id:
            query = query.where(AmcDecline.id > uuid.UUID(last_id))

    rows = list(
        (await session.execute(query.order_by(AmcDecline.declined_on.desc(), AmcDecline.id.asc()).limit(limit + 1)))
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    data_rows = rows[:limit]
    next_cursor = (
        encode_cursor({"declined_on": data_rows[-1].declined_on.isoformat(), "last_id": str(data_rows[-1].id)})
        if has_more and data_rows
        else None
    )

    if not data_rows:
        return PageResponse(data=[], page=PageMeta(next_cursor=None, has_more=False, limit=limit))

    client_ids = {d.client_id for d in data_rows}
    offering_ids = {d.offering_id for d in data_rows}
    contract_ids = {d.sale_contract_id for d in data_rows if d.sale_contract_id}

    clients = {
        c.id: c for c in (await session.execute(select(Client).where(Client.id.in_(client_ids)))).scalars().all()
    }
    offerings = {
        o.id: o for o in (await session.execute(select(Offering).where(Offering.id.in_(offering_ids)))).scalars().all()
    }
    contracts = {
        c.id: c for c in (await session.execute(select(Contract).where(Contract.id.in_(contract_ids)))).scalars().all()
    } if contract_ids else {}

    out = [
        AmcDeclineResponse(
            id=d.id,
            client=ClientRef(id=d.client_id, name=clients[d.client_id].name),
            sale_contract_id=d.sale_contract_id,
            sale_contract_no=contracts[d.sale_contract_id].contract_no if d.sale_contract_id in contracts else None,
            quotation_line_no=d.quotation_line_no,
            offering=AmcDeclineOfferingRef(id=d.offering_id, name=offerings[d.offering_id].name),
            declined_on=d.declined_on,
            reason=d.reason,
            converted_amc_id=d.converted_amc_id,
        )
        for d in data_rows
    ]
    return PageResponse(data=out, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))
