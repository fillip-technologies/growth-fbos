"""AMC entitlement period tracking, usage recording, over-limit billing lines, and coverage checks."""

from datetime import date, timedelta
from decimal import Decimal
import uuid
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcAlreadyBilledError,
    AmcChoiceInvalidError,
    AmcNotActiveError,
    AmcNotFoundError,
    AmcUsageNotFoundError,
    InvalidStateTransitionError,
)
from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcSettingsItem, AmcUsageEntry
from models.billing import BillingSchedule, BillingScheduleLine
from schemas.amc import (
    AmcCoverageResponse,
    AmcEntitlement,
    AmcEntitlementUsage,
    AmcPlanTerms,
    AmcServiceLevel,
    AmcUsageCreate,
    AmcUsageEntryResponse,
    AmcUsageResponse,
    InternalAmcUsageCreate,
)
from schemas.common import Money
from services.amc_plans import PERIOD_MONTHS, add_months_preserving_day
from services.amc_settings import AmcSettingsService


def period_window(amc: Amc, terms: AmcPlanTerms, per: str, target_date: date) -> tuple[date, date]:
    """Return (period_start, period_end) containing `target_date` for `per='term'` or `per='period'`."""
    if per == "term":
        return amc.start_date, amc.end_date
    months = PERIOD_MONTHS[terms.billing_period]
    index = 0
    last_window = (amc.start_date, amc.end_date)
    while True:
        p_start = add_months_preserving_day(amc.start_date, index * months)
        if p_start > amc.end_date:
            break
        next_start = add_months_preserving_day(amc.start_date, (index + 1) * months)
        p_end = min(next_start - timedelta(days=1), amc.end_date)
        last_window = (p_start, p_end)
        if target_date <= p_end:
            return p_start, p_end
        index += 1
    return last_window


async def _entitlement_settings(
    session: AsyncSession, org_id: uuid.UUID
) -> dict[str, AmcSettingsItem]:
    await AmcSettingsService.ensure_seeded(session, org_id)
    rows = (
        await session.execute(
            select(AmcSettingsItem).where(
                AmcSettingsItem.organization_id == org_id,
                AmcSettingsItem.list_name == "entitlement_kind",
            )
        )
    ).scalars().all()
    return {row.key: row for row in rows}


def _find_entitlement(terms: AmcPlanTerms, kind: str) -> Optional[AmcEntitlement]:
    for ent in terms.entitlements:
        if ent.kind == kind:
            return ent
    return None


async def _used_in_window(
    session: AsyncSession,
    amc_id: uuid.UUID,
    kind: str,
    per: str,
    p_start: date,
) -> Decimal:
    query = select(func.coalesce(func.sum(AmcUsageEntry.quantity), 0)).where(
        AmcUsageEntry.amc_id == amc_id,
        AmcUsageEntry.kind == kind,
    )
    if per == "period":
        query = query.where(AmcUsageEntry.period_start == p_start)
    raw = (await session.execute(query)).scalar_one()
    return to_decimal(raw)


async def usage_warning_map(session: AsyncSession, amcs: list[Amc]) -> dict[uuid.UUID, bool]:
    """Return {amc_id: True} when any entitlement of the AMC is at >= 80% used in its current period."""
    if not amcs:
        return {}
    today = date.today()
    amc_ids = [a.id for a in amcs]
    entries = (
        await session.execute(
            select(AmcUsageEntry.amc_id, AmcUsageEntry.kind, AmcUsageEntry.period_start, AmcUsageEntry.quantity)
            .where(AmcUsageEntry.amc_id.in_(amc_ids))
        )
    ).all()

    by_amc_kind_period: dict[tuple[uuid.UUID, str, date], Decimal] = {}
    by_amc_kind_total: dict[tuple[uuid.UUID, str], Decimal] = {}
    for amc_id, kind, p_start, qty in entries:
        q_dec = to_decimal(qty)
        by_amc_kind_period[(amc_id, kind, p_start)] = by_amc_kind_period.get((amc_id, kind, p_start), Decimal(0)) + q_dec
        by_amc_kind_total[(amc_id, kind)] = by_amc_kind_total.get((amc_id, kind), Decimal(0)) + q_dec

    warnings: dict[uuid.UUID, bool] = {}
    for amc in amcs:
        terms = AmcPlanTerms.model_validate(amc.terms)
        warn = False
        for ent in terms.entitlements:
            if ent.quantity is None or ent.quantity <= 0:
                continue
            p_start, _ = period_window(amc, terms, ent.per, today)
            used = (
                by_amc_kind_period.get((amc.id, ent.kind, p_start), Decimal(0))
                if ent.per == "period"
                else by_amc_kind_total.get((amc.id, ent.kind), Decimal(0))
            )
            if used >= Decimal("0.8") * Decimal(ent.quantity):
                warn = True
                break
        warnings[amc.id] = warn
    return warnings


async def _get_amc_in_org(session: AsyncSession, org_id: uuid.UUID, amc_id: uuid.UUID) -> Amc:
    amc = await session.get(Amc, amc_id)
    if amc is None or amc.organization_id != org_id:
        raise AmcNotFoundError(str(amc_id))
    return amc


async def get_usage(session: AsyncSession, org_id: uuid.UUID, amc_id: uuid.UUID) -> AmcUsageResponse:
    amc = await _get_amc_in_org(session, org_id, amc_id)
    terms = AmcPlanTerms.model_validate(amc.terms)
    settings_map = await _entitlement_settings(session, org_id)
    today = date.today()

    entitlements_out: list[AmcEntitlementUsage] = []
    for ent in terms.entitlements:
        p_start, p_end = period_window(amc, terms, ent.per, today)
        used = await _used_in_window(session, amc.id, ent.kind, ent.per, p_start)
        used_float = float(used)
        left_float = max(0.0, float(ent.quantity) - used_float) if ent.quantity is not None else None
        over_limit = ent.quantity is not None and used > Decimal(ent.quantity)
        meta = settings_map.get(ent.kind)
        entitlements_out.append(
            AmcEntitlementUsage(
                kind=ent.kind,
                label=meta.label if meta else ent.kind.replace("_", " ").title(),
                unit=meta.unit if meta else None,
                quantity=ent.quantity,
                per=ent.per,
                used=used_float,
                left=left_float,
                period_start=p_start,
                period_end=p_end,
                overage_price=ent.overage_price,
                over_limit=over_limit,
            )
        )

    entries = (
        await session.execute(
            select(AmcUsageEntry)
            .where(AmcUsageEntry.amc_id == amc.id, AmcUsageEntry.organization_id == org_id)
            .order_by(AmcUsageEntry.used_on.desc(), AmcUsageEntry.created_at.desc())
            .limit(50)
        )
    ).scalars().all()

    return AmcUsageResponse(
        entitlements=entitlements_out,
        entries=[AmcUsageEntryResponse.model_validate(e) for e in entries],
    )


async def _resolve_kind_by_counted_by(
    session: AsyncSession, org_id: uuid.UUID, terms: AmcPlanTerms, counted_by: str
) -> Optional[str]:
    settings_map = await _entitlement_settings(session, org_id)
    plan_kinds = {ent.kind for ent in terms.entitlements}
    for key, item in settings_map.items():
        if item.counted_by == counted_by and item.active and key in plan_kinds:
            return key
    for key, item in settings_map.items():
        if item.counted_by == counted_by and item.active:
            return key
    return None


async def check_coverage(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    *,
    kind: Optional[str] = None,
    on_date: Optional[date] = None,
    priority: Optional[str] = None,
    counted_by: Optional[str] = None,
) -> AmcCoverageResponse:
    amc = await _get_amc_in_org(session, org_id, amc_id)
    terms = AmcPlanTerms.model_validate(amc.terms)
    target = on_date or date.today()
    resolved_kind = kind
    if resolved_kind is None and counted_by is not None:
        resolved_kind = await _resolve_kind_by_counted_by(session, org_id, terms, counted_by)

    if amc.status not in ("active", "expiring") or not (amc.start_date <= target <= amc.end_date):
        return AmcCoverageResponse(
            amc_no=amc.amc_no,
            client_id=amc.client_id,
            kind=resolved_kind,
            covered=False,
            over_limit=False,
            reason="not_active",
            service_level=None,
        )

    service_level: Optional[AmcServiceLevel] = None
    if priority:
        for sl in terms.service_levels:
            if sl.priority == priority:
                service_level = sl
                break

    if not resolved_kind:
        return AmcCoverageResponse(
            amc_no=amc.amc_no,
            client_id=amc.client_id,
            kind=resolved_kind,
            covered=True,
            over_limit=False,
            reason=None,
            service_level=service_level,
        )

    ent = _find_entitlement(terms, resolved_kind)
    if ent is None:
        return AmcCoverageResponse(
            amc_no=amc.amc_no,
            client_id=amc.client_id,
            kind=resolved_kind,
            covered=False,
            over_limit=False,
            reason="not_included",
            service_level=service_level,
        )

    p_start, _ = period_window(amc, terms, ent.per, target)
    used = await _used_in_window(session, amc.id, ent.kind, ent.per, p_start)
    if ent.quantity is not None and used >= Decimal(ent.quantity):
        return AmcCoverageResponse(
            amc_no=amc.amc_no,
            client_id=amc.client_id,
            kind=resolved_kind,
            covered=True,
            over_limit=True,
            billable_price=ent.overage_price,
            reason="over_limit",
            service_level=service_level,
        )

    return AmcCoverageResponse(
        amc_no=amc.amc_no,
        client_id=amc.client_id,
        kind=resolved_kind,
        covered=True,
        over_limit=False,
        billable_price=None,
        reason=None,
        service_level=service_level,
    )


async def record_usage(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    *,
    kind: str,
    quantity: float,
    source: str,
    source_id: Optional[uuid.UUID],
    used_on: date,
    note: Optional[str],
    created_by: Optional[uuid.UUID],
) -> tuple[AmcUsageEntryResponse, bool]:
    """Record a usage entry (returns `(entry, created)`). Idempotent on `(amc_id, source, source_id)`."""
    amc = await _get_amc_in_org(session, org_id, amc_id)
    if source_id is not None:
        existing = (
            await session.execute(
                select(AmcUsageEntry).where(
                    AmcUsageEntry.amc_id == amc.id,
                    AmcUsageEntry.source == source,
                    AmcUsageEntry.source_id == source_id,
                )
            )
        ).scalars().first()
        if existing is not None:
            return AmcUsageEntryResponse.model_validate(existing), False

    if amc.status not in ("active", "expiring"):
        raise AmcNotActiveError(amc.status)

    terms = AmcPlanTerms.model_validate(amc.terms)
    settings_map = await _entitlement_settings(session, org_id)
    ent = _find_entitlement(terms, kind)
    if ent is None and kind not in settings_map:
        raise AmcChoiceInvalidError(f"Unknown entitlement kind '{kind}'.")

    p_start, _ = period_window(amc, terms, ent.per if ent else "term", used_on)
    qty_dec = to_decimal(quantity)

    billable = False
    billing_line_id: Optional[uuid.UUID] = None
    if ent is not None and ent.quantity is not None:
        used_before = await _used_in_window(session, amc.id, ent.kind, ent.per, p_start)
        used_after = used_before + qty_dec
        limit_dec = Decimal(ent.quantity)
        if used_after > limit_dec and ent.overage_price is not None:
            overage_qty = used_after - max(used_before, limit_dec)
            extra_amount = round_money(to_decimal(ent.overage_price.amount) * overage_qty, amc.currency)
            billable = True
            schedule = (
                await session.execute(
                    select(BillingSchedule).where(BillingSchedule.context_id == amc.amc_contract_id)
                )
            ).scalars().first()
            if schedule is not None and extra_amount > Decimal(0):
                max_seq = (
                    await session.scalar(
                        select(func.max(BillingScheduleLine.seq)).where(BillingScheduleLine.schedule_id == schedule.id)
                    )
                    or 0
                )
                label = settings_map[kind].label if kind in settings_map else kind.replace("_", " ").title()
                line = BillingScheduleLine(
                    schedule_id=schedule.id,
                    seq=int(max_seq) + 1,
                    milestone_type="extra_use",
                    due_date=None,
                    amount=extra_amount,
                    description=f"Extra {label} ({used_on.isoformat()})",
                    status="planned",
                    version=1,
                )
                session.add(line)
                await session.flush()
                billing_line_id = line.id

    entry = AmcUsageEntry(
        organization_id=org_id,
        amc_id=amc.id,
        kind=kind,
        quantity=qty_dec,
        source=source,
        source_id=source_id,
        used_on=used_on,
        period_start=p_start,
        billable=billable,
        billing_line_id=billing_line_id,
        note=(note or "").strip() or None,
        created_by=created_by,
    )
    session.add(entry)
    await session.flush()
    return AmcUsageEntryResponse.model_validate(entry), True


async def record_manual_usage(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    payload: AmcUsageCreate,
    actor_user_id: Optional[uuid.UUID],
) -> AmcUsageEntryResponse:
    entry, _ = await record_usage(
        session,
        org_id,
        amc_id,
        kind=payload.kind,
        quantity=payload.quantity,
        source=payload.source,
        source_id=payload.source_id,
        used_on=payload.used_on,
        note=payload.note,
        created_by=actor_user_id,
    )
    return entry


async def record_internal_usage(
    session: AsyncSession,
    amc_id: uuid.UUID,
    payload: InternalAmcUsageCreate,
) -> tuple[AmcUsageEntryResponse, bool]:
    return await record_usage(
        session,
        payload.organization_id,
        amc_id,
        kind=payload.kind,
        quantity=payload.quantity,
        source=payload.source,
        source_id=payload.source_id,
        used_on=payload.used_on,
        note=payload.note,
        created_by=None,
    )


async def delete_manual_usage(
    session: AsyncSession,
    org_id: uuid.UUID,
    amc_id: uuid.UUID,
    entry_id: uuid.UUID,
) -> None:
    await _get_amc_in_org(session, org_id, amc_id)
    entry = await session.get(AmcUsageEntry, entry_id)
    if entry is None or entry.organization_id != org_id or entry.amc_id != amc_id:
        raise AmcUsageNotFoundError(str(entry_id))
    if entry.source != "manual":
        raise InvalidStateTransitionError(entry.source, "delete_usage")
    if entry.billing_line_id is not None:
        line = await session.get(BillingScheduleLine, entry.billing_line_id)
        if line is not None:
            if line.status == "invoiced":
                raise AmcAlreadyBilledError(line.invoice_id)
            if line.status in ("planned", "ready"):
                line.status = "cancelled"
                line.version += 1
    await session.delete(entry)
    await session.flush()
