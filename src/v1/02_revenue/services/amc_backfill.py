"""Backfill existing `contract_type == 'amc'` contracts into `amcs` rows (A9)."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcPlan, AmcPlanVersion
from models.client import Client
from models.contract import Contract, ContractTerm
from models.offering import Offering
from schemas.amc import AmcPlanTerms, AmcPricing
from schemas.common import Money
from services import amc_settings
from services.amc_service import add_months_preserving_day, next_amc_no

IMPORTED_PLAN_CODE = "IMPORTED-AMC"
IMPORTED_PLAN_NAME = "Imported AMC"

_STATUS_MAP = {
    "active": "active",
    "expired": "expired",
    "completed": "expired",
    "cancelled": "cancelled",
    "terminated": "cancelled",
    "pending_signature": "pending_signature",
    "draft": "pending_signature",
}


@dataclass(frozen=True)
class BackfillCandidate:
    organization_id: uuid.UUID
    contract_id: uuid.UUID
    contract_no: str
    client_id: uuid.UUID
    contract_status: str
    amc_status: str
    start_date: date
    end_date: date
    price: Decimal
    currency: str
    first_offering_id: Optional[uuid.UUID]
    owner_user_id: Optional[uuid.UUID]


@dataclass
class BackfillReport:
    checked: int = 0
    created: int = 0
    plans_created: int = 0
    candidates: list[BackfillCandidate] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _map_status(contract_status: str) -> Optional[str]:
    return _STATUS_MAP.get(contract_status)


async def inspect_backfill(
    session: AsyncSession,
    organization_id: Optional[uuid.UUID] = None,
) -> tuple[BackfillReport, dict[uuid.UUID, list[BackfillCandidate]], dict[uuid.UUID, uuid.UUID]]:
    """
    Validate every `contract_type='amc'` contract without an `amcs` row before modifying anything.
    Returns (report, candidates_by_org, offering_by_org).
    """
    report = BackfillReport()
    query = select(Contract).where(Contract.contract_type == "amc")
    if organization_id is not None:
        query = query.where(Contract.organization_id == organization_id)
    contracts = (
        await session.execute(query.order_by(Contract.organization_id.asc(), Contract.start_date.asc(), Contract.contract_no.asc()))
    ).scalars().all()

    report.checked = len(contracts)
    if not contracts:
        return report, {}, {}

    contract_ids = [c.id for c in contracts]
    existing_contract_ids = set(
        (
            await session.execute(select(Amc.amc_contract_id).where(Amc.amc_contract_id.in_(contract_ids)))
        ).scalars().all()
    )
    missing = [c for c in contracts if c.id not in existing_contract_ids]
    if not missing:
        return report, {}, {}

    missing_ids = [c.id for c in missing]
    first_offering_by_contract: dict[uuid.UUID, uuid.UUID] = {}
    for term in (
        await session.execute(
            select(ContractTerm).where(ContractTerm.contract_id.in_(missing_ids)).order_by(ContractTerm.id.asc())
        )
    ).scalars().all():
        first_offering_by_contract.setdefault(term.contract_id, term.offering_id)

    client_ids = {c.client_id for c in missing}
    clients = {
        c.id: c for c in (await session.execute(select(Client).where(Client.id.in_(client_ids)))).scalars().all()
    }

    offering_ids = set(first_offering_by_contract.values())
    offerings = {
        o.id: o for o in (await session.execute(select(Offering).where(Offering.id.in_(offering_ids)))).scalars().all()
    } if offering_ids else {}

    org_ids = sorted({c.organization_id for c in missing}, key=str)
    existing_plans = {
        p.organization_id: p
        for p in (
            await session.execute(
                select(AmcPlan).where(
                    AmcPlan.organization_id.in_(org_ids),
                    AmcPlan.name == IMPORTED_PLAN_NAME,
                )
            )
        ).scalars().all()
    }

    by_org: dict[uuid.UUID, list[BackfillCandidate]] = {}
    offering_by_org: dict[uuid.UUID, uuid.UUID] = {}

    for c in missing:
        mapped = _map_status(c.status)
        if mapped is None:
            report.errors.append(f"Contract {c.contract_no} ({c.id}): unsupported status {c.status!r}")
        if c.start_date is None:
            report.errors.append(f"Contract {c.contract_no} ({c.id}): missing start_date")
            continue
        price = round_money(to_decimal(c.total_value), c.currency)
        if price < 0:
            report.errors.append(f"Contract {c.contract_no} ({c.id}): negative total_value {price}")
        end_dt = c.end_date or (add_months_preserving_day(c.start_date, 12) - timedelta(days=1))
        if end_dt < c.start_date:
            report.errors.append(f"Contract {c.contract_no} ({c.id}): end_date before start_date")

        off_id = first_offering_by_contract.get(c.id)
        if off_id is not None and (off_id not in offerings or offerings[off_id].organization_id != c.organization_id):
            report.errors.append(f"Contract {c.contract_no} ({c.id}): first term offering {off_id} missing or cross-org")
            off_id = None

        client = clients.get(c.client_id)
        if client is None:
            report.errors.append(f"Contract {c.contract_no} ({c.id}): client {c.client_id} missing")

        cand = BackfillCandidate(
            organization_id=c.organization_id,
            contract_id=c.id,
            contract_no=c.contract_no,
            client_id=c.client_id,
            contract_status=c.status,
            amc_status=mapped or c.status,
            start_date=c.start_date,
            end_date=end_dt,
            price=price,
            currency=c.currency,
            first_offering_id=off_id,
            owner_user_id=client.owner_user_id if client else None,
        )
        report.candidates.append(cand)
        by_org.setdefault(c.organization_id, []).append(cand)
        if off_id is not None and c.organization_id not in offering_by_org:
            offering_by_org[c.organization_id] = off_id

    for oid in org_ids:
        if oid in existing_plans:
            offering_by_org[oid] = existing_plans[oid].billed_as_offering_id
        elif oid not in offering_by_org:
            report.errors.append(
                f"Organization {oid}: no existing '{IMPORTED_PLAN_NAME}' plan and no contract term offering to bill as"
            )

    return report, by_org, offering_by_org


async def _ensure_imported_plan(
    session: AsyncSession,
    org_id: uuid.UUID,
    billed_as_offering_id: uuid.UUID,
    currency: str,
) -> tuple[AmcPlan, AmcPlanVersion, AmcPlanTerms, bool]:
    plan = (
        await session.execute(
            select(AmcPlan).where(AmcPlan.organization_id == org_id, AmcPlan.name == IMPORTED_PLAN_NAME)
        )
    ).scalars().first()
    if plan is not None:
        version = (
            await session.execute(
                select(AmcPlanVersion).where(
                    AmcPlanVersion.plan_id == plan.id,
                    AmcPlanVersion.version_no == plan.current_version,
                )
            )
        ).scalar_one()
        return plan, version, AmcPlanTerms.model_validate(version.terms), False

    settings = await amc_settings.AmcSettingsService.get_settings(session, org_id)
    cov_key = next((item.key for item in settings.coverage_types if item.active), "comprehensive")
    terms = AmcPlanTerms(
        coverage_type=cov_key,
        pricing=AmcPricing(type="flat", amount=Money(amount=0, currency=currency)),
    )
    terms_json = terms.model_dump(mode="json")

    plan = AmcPlan(
        organization_id=org_id,
        code=IMPORTED_PLAN_CODE,
        name=IMPORTED_PLAN_NAME,
        billed_as_offering_id=billed_as_offering_id,
        status="active",
        current_version=1,
    )
    session.add(plan)
    await session.flush()

    version = AmcPlanVersion(
        plan_id=plan.id,
        version_no=1,
        terms=terms_json,
    )
    session.add(version)
    await session.flush()
    return plan, version, terms, True


async def _apply_org_candidates(
    session: AsyncSession,
    org_id: uuid.UUID,
    candidates: list[BackfillCandidate],
    billed_as_offering_id: uuid.UUID,
) -> tuple[int, int]:
    plan, version, terms, plan_created = await _ensure_imported_plan(
        session, org_id, billed_as_offering_id, candidates[0].currency
    )
    terms_json = terms.model_dump(mode="json")
    created = 0
    for cand in candidates:
        existing = (
            await session.scalar(select(Amc.id).where(Amc.amc_contract_id == cand.contract_id))
        )
        if existing is not None:
            continue
        session.add(
            Amc(
                organization_id=org_id,
                amc_no=await next_amc_no(session, org_id),
                client_id=cand.client_id,
                sale_contract_id=None,
                quotation_line_no=None,
                amc_contract_id=cand.contract_id,
                plan_id=plan.id,
                plan_version_no=version.version_no,
                terms=terms_json,
                start_date=cand.start_date,
                end_date=cand.end_date,
                price=cand.price,
                currency=cand.currency,
                status=cand.amc_status,
                created_at_onboarding=False,
                owner_user_id=cand.owner_user_id,
                version=1,
            )
        )
        await session.flush()
        created += 1
    return created, (1 if plan_created else 0)


async def backfill_amcs(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> BackfillReport:
    """Inspect all candidate contracts first; when `apply=True` and clean, backfill one transaction per org."""
    async with session_factory() as check_session:
        report, by_org, offering_by_org = await inspect_backfill(check_session, organization_id)

    if not apply or report.errors or not by_org:
        return report

    for org_id, candidates in by_org.items():
        async with session_factory() as org_session:
            created, plans = await _apply_org_candidates(
                org_session, org_id, candidates, offering_by_org[org_id]
            )
            await org_session.commit()
            report.created += created
            report.plans_created += plans
    return report
