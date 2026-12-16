"""Customer AMC creation at onboarding, Add-AMC later, activation/cancellation hooks, and formatting."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcAlreadyExistsError,
    AmcChoiceInvalidError,
    AmcChoiceMissingError,
    AmcNotFoundError,
    AmcPlanNotOfferedError,
    AmcRequiredError,
    InvalidStateTransitionError,
)
from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcCoveredItem, AmcDecline, AmcPlan, AmcPlanVersion, OfferingAmcOption
from models.client import Client
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.offering import Offering
from models.opportunity import Opportunity
from models.quotation import Quotation, QuotationItem
from schemas.amc import (
    AmcAddRequest,
    AmcChoice,
    AmcPlanRef,
    AmcPlanTerms,
    AmcResponse,
    AmcStatus,
)
from schemas.common import Money
from schemas.contract import ContractAmcOf, ContractAmcSummary
from schemas.opportunity import ClientRef
from services.amc_plans import PERIOD_MONTHS, add_months_preserving_day, quote_amc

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

    out: list[AmcResponse] = []
    for amc in amcs:
        client = clients[amc.client_id]
        plan = plans[amc.plan_id]
        amc_contract = contracts[amc.amc_contract_id]
        sale_contract = contracts.get(amc.sale_contract_id) if amc.sale_contract_id else None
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
                usage_warning=False,
                terms=AmcPlanTerms.model_validate(amc.terms),
                plan_version_no=amc.plan_version_no,
                quotation_line_no=amc.quotation_line_no,
                previous_amc_id=amc.previous_amc_id,
                renewed_by_amc_id=amc.renewed_by_amc_id,
                attributes=amc.attributes,
                version=amc.version,
            )
        )
    return out
