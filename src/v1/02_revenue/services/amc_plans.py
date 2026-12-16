"""AMC plan catalogue, versioned terms validation, and lifecycle."""

from datetime import date, timedelta
from decimal import Decimal
import uuid
from typing import Any, Optional

from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcOptionsInvalidError,
    AmcPlanNotFoundError,
    AmcPlanOfferingInvalidError,
    AmcPlanTermsInvalidError,
    DuplicateCodeError,
    OfferingNotFoundError,
    PreconditionRequiredError,
    VersionConflictError,
)
from finance.fiscal import safe_date
from finance.money import as_float, round_money, to_decimal
from models.amc import Amc, AmcPlan, AmcPlanVersion, AmcSettingsItem, OfferingAmcOption
from models.offering import Offering
from models.quotation import QuotationItem
from schemas.amc import (
    AmcBilledAsOffering,
    AmcPlanCreate,
    AmcPlanDetailResponse,
    AmcPlanResponse,
    AmcPlanStatusUpdate,
    AmcPlanTerms,
    AmcPlanUpdate,
    AmcPlanVersionResponse,
    AmcPlanVersionSummary,
    QuotationAmcChoiceLineResponse,
    QuotationAmcChoicesResponse,
    QuotationAmcOptionResponse,
)
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.offering import OfferingAmcOptionResponse, OfferingAmcOptionsUpdate
from services.amc_settings import AmcSettingsService
from services.quotation_service import get_quote_in_org

PERIOD_MONTHS = {"month": 1, "quarter": 3, "year": 12}


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    cleaned = if_match.strip().strip('"').replace("W/", "")
    if not cleaned.isdigit() or int(cleaned) != current_version:
        raise VersionConflictError(current_version)


async def _validate_billed_as_offering(
    session: AsyncSession, org_id: uuid.UUID, offering_id: uuid.UUID
) -> Offering:
    offering = await session.get(Offering, offering_id)
    if offering is None or offering.organization_id != org_id:
        raise AmcPlanOfferingInvalidError("Billed-as offering not found in this organization.")
    if offering.status != "active":
        raise AmcPlanOfferingInvalidError("Billed-as offering must be active.")
    if offering.product_line != "amc":
        raise AmcPlanOfferingInvalidError("Billed-as offering must have product line 'amc'.")
    return offering


async def _active_setting_keys(session: AsyncSession, org_id: uuid.UUID) -> dict[str, set[str]]:
    await AmcSettingsService.ensure_seeded(session, org_id)
    rows = (
        await session.execute(
            select(AmcSettingsItem.list_name, AmcSettingsItem.key).where(
                AmcSettingsItem.organization_id == org_id,
                AmcSettingsItem.active.is_(True),
            )
        )
    ).all()
    active: dict[str, set[str]] = {"coverage_type": set(), "entitlement_kind": set(), "exclusion": set()}
    for list_name, key in rows:
        if list_name in active:
            active[list_name].add(key)
    return active


async def validate_plan_terms(session: AsyncSession, org_id: uuid.UUID, raw_terms: object) -> AmcPlanTerms:
    try:
        terms = AmcPlanTerms.model_validate(raw_terms)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "terms"
        raise AmcPlanTermsInvalidError(field, first.get("msg", "Invalid AMC plan terms.")) from exc

    period_unit = PERIOD_MONTHS[terms.billing_period]
    if terms.term_months % period_unit != 0:
        raise AmcPlanTermsInvalidError(
            "term_months",
            f"Term ({terms.term_months} months) must be a whole number of {terms.billing_period}s.",
        )

    if terms.start_rule.type == "after_months" and terms.start_rule.months is None:
        raise AmcPlanTermsInvalidError("start_rule.months", "Say how many months after the sale the AMC starts.")
    if terms.start_rule.type == "with_sale" and terms.start_rule.months is not None:
        raise AmcPlanTermsInvalidError("start_rule.months", "Leave months empty when starting with the sale.")

    if terms.pricing.type in ("flat", "per_item"):
        if terms.pricing.amount is None or terms.pricing.amount.amount <= 0:
            raise AmcPlanTermsInvalidError("pricing.amount", "Price amount must be greater than zero.")
        if terms.pricing.percent is not None:
            raise AmcPlanTermsInvalidError("pricing.percent", "Leave percent empty for flat or per-item pricing.")
    elif terms.pricing.type == "percent_of_line":
        if terms.pricing.percent is None or terms.pricing.percent <= 0 or terms.pricing.percent > 100:
            raise AmcPlanTermsInvalidError("pricing.percent", "Percent must be greater than 0 and at most 100.")
        if terms.pricing.amount is not None:
            raise AmcPlanTermsInvalidError("pricing.amount", "Leave amount empty for percent-of-line pricing.")

    seen_priorities: set[str] = set()
    for sl in terms.service_levels:
        if sl.priority in seen_priorities:
            raise AmcPlanTermsInvalidError(
                "service_levels", f"Duplicate service level priority '{sl.priority}'."
            )
        seen_priorities.add(sl.priority)

    seen_kinds: set[str] = set()
    for ent in terms.entitlements:
        if ent.kind in seen_kinds:
            raise AmcPlanTermsInvalidError("entitlements", f"Duplicate entitlement kind '{ent.kind}'.")
        seen_kinds.add(ent.kind)
        if ent.overage_price is not None and ent.overage_price.amount < 0:
            raise AmcPlanTermsInvalidError("entitlements.overage_price", "Overage price cannot be negative.")

    cleaned_extras: list[str] = []
    for extra in terms.extra_exclusions:
        text = extra.strip()
        if not text:
            raise AmcPlanTermsInvalidError("extra_exclusions", "Extra exclusions cannot be blank.")
        if len(text) > 200:
            raise AmcPlanTermsInvalidError("extra_exclusions", "Each extra exclusion must be at most 200 characters.")
        cleaned_extras.append(text)
    terms.extra_exclusions = cleaned_extras

    active_keys = await _active_setting_keys(session, org_id)
    if terms.coverage_type not in active_keys["coverage_type"]:
        raise AmcPlanTermsInvalidError(
            "coverage_type", f"Coverage type '{terms.coverage_type}' is unknown or inactive."
        )
    for ent in terms.entitlements:
        if ent.kind not in active_keys["entitlement_kind"]:
            raise AmcPlanTermsInvalidError(
                "entitlements.kind", f"Entitlement kind '{ent.kind}' is unknown or inactive."
            )
    deduped_exclusions: list[str] = []
    seen_exclusions: set[str] = set()
    for key in terms.exclusions:
        if key not in active_keys["exclusion"]:
            raise AmcPlanTermsInvalidError("exclusions", f"Exclusion '{key}' is unknown or inactive.")
        if key not in seen_exclusions:
            seen_exclusions.add(key)
            deduped_exclusions.append(key)
    terms.exclusions = deduped_exclusions
    return terms


def _normalize_terms_json(raw: dict) -> dict:
    return AmcPlanTerms.model_validate(raw).model_dump(mode="json")


async def _get_plan_in_org(session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID) -> AmcPlan:
    plan = await session.get(AmcPlan, plan_id)
    if plan is None or plan.organization_id != org_id:
        raise AmcPlanNotFoundError(str(plan_id))
    return plan


async def _format_plans(
    session: AsyncSession, plans: list[AmcPlan]
) -> list[AmcPlanResponse]:
    if not plans:
        return []
    plan_ids = [p.id for p in plans]
    offering_ids = {p.billed_as_offering_id for p in plans}

    offerings = {
        o.id: o
        for o in (await session.execute(select(Offering).where(Offering.id.in_(offering_ids)))).scalars().all()
    }
    versions_rows = (
        await session.execute(
            select(AmcPlanVersion).where(AmcPlanVersion.plan_id.in_(plan_ids))
        )
    ).scalars().all()
    terms_by_plan_ver = {(v.plan_id, v.version_no): v.terms for v in versions_rows}
    used_counts = {
        plan_id: count
        for plan_id, count in (
            await session.execute(
                select(OfferingAmcOption.amc_plan_id, func.count(OfferingAmcOption.id))
                .where(OfferingAmcOption.amc_plan_id.in_(plan_ids))
                .group_by(OfferingAmcOption.amc_plan_id)
            )
        ).all()
    }
    active_amc_counts = {
        plan_id: count
        for plan_id, count in (
            await session.execute(
                select(Amc.plan_id, func.count(Amc.id))
                .where(Amc.plan_id.in_(plan_ids), Amc.status.in_(("scheduled", "active", "expiring")))
                .group_by(Amc.plan_id)
            )
        ).all()
    }

    out: list[AmcPlanResponse] = []
    for plan in plans:
        offering = offerings[plan.billed_as_offering_id]
        raw_terms = terms_by_plan_ver[(plan.id, plan.current_version)]
        out.append(
            AmcPlanResponse(
                id=plan.id,
                code=plan.code,
                name=plan.name,
                status=plan.status,  # type: ignore[arg-type]
                billed_as=AmcBilledAsOffering.model_validate(offering),
                current_version=plan.current_version,
                terms=AmcPlanTerms.model_validate(raw_terms),
                attributes=plan.attributes,
                version=plan.version,
                used_by_offerings=int(used_counts.get(plan.id, 0)),
                active_amcs=int(active_amc_counts.get(plan.id, 0)),
            )
        )
    return out


def add_months_preserving_day(day: date, months: int) -> date:
    """Add `months` calendar months, clamping to the target month's last day."""
    total = day.month - 1 + months
    return safe_date(day.year + total // 12, total % 12 + 1, day.day)


def quote_amc(
    plan_terms: AmcPlanTerms,
    line: Any,
    start_date: date,
    currency: str = "INR",
) -> tuple[Decimal, date, date]:
    """Compute (price, amc_start_date, amc_end_date) for an AMC plan on a quotation line."""
    qty = to_decimal(getattr(line, "quantity", 1))
    line_value = to_decimal(getattr(line, "net_price", 0))
    pricing = plan_terms.pricing
    if pricing.type == "flat":
        raw_price = to_decimal(pricing.amount.amount if pricing.amount else 0)
    elif pricing.type == "per_item":
        raw_price = to_decimal(pricing.amount.amount if pricing.amount else 0) * qty
    else:
        raw_price = line_value * to_decimal(pricing.percent or 0) / Decimal("100")

    price = round_money(raw_price, currency)
    if plan_terms.start_rule.type == "after_months":
        amc_start = add_months_preserving_day(start_date, plan_terms.start_rule.months or 0)
    else:
        amc_start = start_date
    amc_end = add_months_preserving_day(amc_start, plan_terms.term_months) - timedelta(days=1)
    return price, amc_start, amc_end


def summarize_amc_terms(terms: AmcPlanTerms, labels_by_list: dict[str, dict[str, str]]) -> str:
    """Build a concise plain-words summary like 'Comprehensive · 4 preventive visits a year · 4-hour response'."""
    parts: list[str] = []
    cov_label = labels_by_list.get("coverage_type", {}).get(terms.coverage_type, terms.coverage_type)
    short_cov = cov_label.split("(")[0].strip() or cov_label
    parts.append(short_cov)

    ent_labels = labels_by_list.get("entitlement_kind", {})
    for ent in terms.entitlements[:2]:
        ent_label = ent_labels.get(ent.kind, ent.kind).lower()
        per_label = f"a {terms.billing_period}" if ent.per == "period" else f"{terms.term_months} months"
        if ent.quantity is None:
            parts.append(f"Unlimited {ent_label}")
        else:
            unit_noun = ent_label if ent.quantity == 1 else f"{ent_label}s"
            parts.append(f"{ent.quantity} {unit_noun} {per_label}")

    if terms.service_levels:
        fastest = min(sl.response_hours for sl in terms.service_levels)
        parts.append(f"{fastest}-hour response")

    return " · ".join(parts)


async def load_offering_amc_options(
    session: AsyncSession, offering_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[OfferingAmcOptionResponse]]:
    """Load configured AMC options for the given offerings, ordered by sort."""
    if not offering_ids:
        return {}
    rows = (
        await session.execute(
            select(OfferingAmcOption, AmcPlan, AmcPlanVersion)
            .join(AmcPlan, AmcPlan.id == OfferingAmcOption.amc_plan_id)
            .join(
                AmcPlanVersion,
                (AmcPlanVersion.plan_id == AmcPlan.id) & (AmcPlanVersion.version_no == AmcPlan.current_version),
            )
            .where(OfferingAmcOption.offering_id.in_(offering_ids))
            .order_by(OfferingAmcOption.sort.asc(), AmcPlan.code.asc())
        )
    ).all()
    grouped: dict[uuid.UUID, list[OfferingAmcOptionResponse]] = {}
    for opt, plan, ver in rows:
        terms = AmcPlanTerms.model_validate(ver.terms)
        grouped.setdefault(opt.offering_id, []).append(
            OfferingAmcOptionResponse(
                plan_id=plan.id,
                code=plan.code,
                name=plan.name,
                is_default=opt.is_default,
                term_months=terms.term_months,
                pricing=terms.pricing,
                start_rule=terms.start_rule,
            )
        )
    return grouped


class AmcPlanService:
    @staticmethod
    async def create_plan(
        session: AsyncSession,
        org_id: uuid.UUID,
        payload: AmcPlanCreate,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> AmcPlanResponse:
        code = payload.code.strip()
        if not code:
            raise AmcPlanTermsInvalidError("code", "Plan code is required.")
        dup = (
            await session.execute(
                select(AmcPlan.id).where(
                    AmcPlan.organization_id == org_id,
                    func.lower(AmcPlan.code) == code.lower(),
                )
            )
        ).first()
        if dup is not None:
            raise DuplicateCodeError(code)

        await _validate_billed_as_offering(session, org_id, payload.billed_as_offering_id)
        terms = await validate_plan_terms(session, org_id, payload.terms)

        plan = AmcPlan(
            organization_id=org_id,
            code=code,
            name=payload.name.strip(),
            billed_as_offering_id=payload.billed_as_offering_id,
            current_version=1,
            status="active",
            attributes=payload.attributes,
            version=1,
        )
        session.add(plan)
        await session.flush()

        ver = AmcPlanVersion(
            plan_id=plan.id,
            version_no=1,
            terms=terms.model_dump(mode="json"),
            created_by=actor_user_id,
        )
        session.add(ver)
        await session.flush()
        return (await _format_plans(session, [plan]))[0]

    @staticmethod
    async def list_plans(
        session: AsyncSession,
        org_id: uuid.UUID,
        status: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
    ) -> PageResponse[AmcPlanResponse]:
        query = select(AmcPlan).where(AmcPlan.organization_id == org_id)
        if status:
            query = query.where(AmcPlan.status == status)
        if q and q.strip():
            needle = f"%{q.strip()}%"
            query = query.where(or_(AmcPlan.code.ilike(needle), AmcPlan.name.ilike(needle)))

        if cursor:
            c_data = decode_cursor(cursor)
            if "last_code" in c_data:
                query = query.where(AmcPlan.code > c_data["last_code"])

        query = query.order_by(AmcPlan.code.asc(), AmcPlan.id.asc()).limit(limit + 1)
        rows = list((await session.execute(query)).scalars().all())
        has_more = len(rows) > limit
        data_rows = rows[:limit]
        next_cursor = encode_cursor({"last_code": data_rows[-1].code}) if has_more and data_rows else None

        return PageResponse(
            data=await _format_plans(session, data_rows),
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    @staticmethod
    async def get_plan(
        session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID
    ) -> AmcPlanDetailResponse:
        plan = await _get_plan_in_org(session, org_id, plan_id)
        base = (await _format_plans(session, [plan]))[0]
        versions = (
            await session.execute(
                select(AmcPlanVersion)
                .where(AmcPlanVersion.plan_id == plan.id)
                .order_by(AmcPlanVersion.version_no.desc())
            )
        ).scalars().all()
        return AmcPlanDetailResponse(
            **base.model_dump(),
            versions=[AmcPlanVersionSummary.model_validate(v) for v in versions],
        )

    @staticmethod
    async def get_plan_version(
        session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID, version_no: int
    ) -> AmcPlanVersionResponse:
        plan = await _get_plan_in_org(session, org_id, plan_id)
        ver = (
            await session.execute(
                select(AmcPlanVersion).where(
                    AmcPlanVersion.plan_id == plan.id,
                    AmcPlanVersion.version_no == version_no,
                )
            )
        ).scalars().first()
        if ver is None:
            raise AmcPlanNotFoundError(f"{plan_id}/versions/{version_no}")
        return AmcPlanVersionResponse(
            version_no=ver.version_no,
            terms=AmcPlanTerms.model_validate(ver.terms),
            created_at=ver.created_at,
        )

    @staticmethod
    async def update_plan(
        session: AsyncSession,
        org_id: uuid.UUID,
        plan_id: uuid.UUID,
        payload: AmcPlanUpdate,
        if_match: Optional[str],
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> AmcPlanResponse:
        plan = await _get_plan_in_org(session, org_id, plan_id)
        _check_if_match(if_match, plan.version)
        await _validate_billed_as_offering(session, org_id, payload.billed_as_offering_id)
        new_terms = await validate_plan_terms(session, org_id, payload.terms)
        new_terms_json = new_terms.model_dump(mode="json")

        current_ver = (
            await session.execute(
                select(AmcPlanVersion).where(
                    AmcPlanVersion.plan_id == plan.id,
                    AmcPlanVersion.version_no == plan.current_version,
                )
            )
        ).scalar_one()

        if _normalize_terms_json(current_ver.terms) != new_terms_json:
            plan.current_version += 1
            session.add(
                AmcPlanVersion(
                    plan_id=plan.id,
                    version_no=plan.current_version,
                    terms=new_terms_json,
                    created_by=actor_user_id,
                )
            )

        plan.name = payload.name.strip()
        plan.billed_as_offering_id = payload.billed_as_offering_id
        plan.attributes = payload.attributes
        plan.version += 1
        await session.flush()
        return (await _format_plans(session, [plan]))[0]

    @staticmethod
    async def set_status(
        session: AsyncSession,
        org_id: uuid.UUID,
        plan_id: uuid.UUID,
        payload: AmcPlanStatusUpdate,
        if_match: Optional[str],
    ) -> AmcPlanResponse:
        plan = await _get_plan_in_org(session, org_id, plan_id)
        _check_if_match(if_match, plan.version)
        plan.status = payload.status
        plan.version += 1
        await session.flush()
        return (await _format_plans(session, [plan]))[0]

    @staticmethod
    async def set_offering_amc_options(
        session: AsyncSession,
        org_id: uuid.UUID,
        offering_id: uuid.UUID,
        payload: OfferingAmcOptionsUpdate,
    ) -> Offering:
        offering = await session.get(Offering, offering_id)
        if offering is None or offering.organization_id != org_id:
            raise OfferingNotFoundError(str(offering_id))
        if offering.product_line == "amc" and (payload.requirement != "none" or payload.options):
            raise AmcOptionsInvalidError(
                "An AMC offering cannot carry AMC options of its own.", field="requirement"
            )

        if payload.requirement == "none":
            if payload.options:
                raise AmcOptionsInvalidError(
                    "Remove AMC options when AMC requirement is set to 'none'.", field="options"
                )
        else:
            if not (1 <= len(payload.options) <= 20):
                raise AmcOptionsInvalidError(
                    "Choose between 1 and 20 AMC plans.", field="options"
                )

        default_count = sum(1 for opt in payload.options if opt.is_default)
        if default_count > 1:
            raise AmcOptionsInvalidError("At most one AMC plan can be marked as default.", field="options")

        plan_ids = [opt.plan_id for opt in payload.options]
        if len(plan_ids) != len(set(plan_ids)):
            raise AmcOptionsInvalidError("Duplicate AMC plan in options.", field="options")

        if plan_ids:
            plans = list(
                (
                    await session.execute(
                        select(AmcPlan).where(
                            AmcPlan.id.in_(plan_ids),
                            AmcPlan.organization_id == org_id,
                            AmcPlan.status == "active",
                        )
                    )
                )
                .scalars()
                .all()
            )
            if len(plans) != len(plan_ids):
                raise AmcOptionsInvalidError(
                    "Every chosen AMC plan must be active and belong to this organization.",
                    field="options",
                )

        offering.amc_requirement = payload.requirement
        await session.execute(
            delete(OfferingAmcOption).where(OfferingAmcOption.offering_id == offering.id)
        )
        await session.flush()
        if payload.options:
            session.add_all(
                [
                    OfferingAmcOption(
                        offering_id=offering.id,
                        amc_plan_id=opt.plan_id,
                        is_default=opt.is_default,
                        sort=idx,
                    )
                    for idx, opt in enumerate(payload.options)
                ]
            )
        await session.flush()
        return offering

    @staticmethod
    async def get_quotation_amc_choices(
        session: AsyncSession,
        org_id: uuid.UUID,
        quotation_id: uuid.UUID,
        start_date: Optional[date] = None,
    ) -> QuotationAmcChoicesResponse:
        quote = await get_quote_in_org(session, org_id, quotation_id)
        base_start = start_date or date.today()
        items = list(
            (
                await session.execute(
                    select(QuotationItem)
                    .where(QuotationItem.quotation_id == quote.id)
                    .order_by(QuotationItem.line_no.asc())
                )
            )
            .scalars()
            .all()
        )
        if not items:
            return QuotationAmcChoicesResponse(lines=[])

        offering_ids = list({item.offering_id for item in items})
        offerings = {
            o.id: o
            for o in (
                await session.execute(
                    select(Offering).where(Offering.id.in_(offering_ids), Offering.organization_id == org_id)
                )
            )
            .scalars()
            .all()
        }
        relevant_offering_ids = [
            oid for oid, off in offerings.items() if (off.amc_requirement or "none") != "none"
        ]
        if not relevant_offering_ids:
            return QuotationAmcChoicesResponse(lines=[])

        opt_rows = (
            await session.execute(
                select(OfferingAmcOption, AmcPlan, AmcPlanVersion)
                .join(AmcPlan, AmcPlan.id == OfferingAmcOption.amc_plan_id)
                .join(
                    AmcPlanVersion,
                    (AmcPlanVersion.plan_id == AmcPlan.id)
                    & (AmcPlanVersion.version_no == AmcPlan.current_version),
                )
                .where(
                    OfferingAmcOption.offering_id.in_(relevant_offering_ids),
                    AmcPlan.organization_id == org_id,
                    AmcPlan.status == "active",
                )
                .order_by(OfferingAmcOption.sort.asc(), AmcPlan.code.asc())
            )
        ).all()

        options_by_offering: dict[uuid.UUID, list[tuple[OfferingAmcOption, AmcPlan, AmcPlanTerms]]] = {}
        for opt, plan, ver in opt_rows:
            options_by_offering.setdefault(opt.offering_id, []).append(
                (opt, plan, AmcPlanTerms.model_validate(ver.terms))
            )

        await AmcSettingsService.ensure_seeded(session, org_id)
        setting_rows = (
            await session.execute(
                select(AmcSettingsItem).where(AmcSettingsItem.organization_id == org_id)
            )
        ).scalars().all()
        labels_by_list: dict[str, dict[str, str]] = {}
        for s in setting_rows:
            labels_by_list.setdefault(s.list_name, {})[s.key] = s.label

        lines_out: list[QuotationAmcChoiceLineResponse] = []
        for item in items:
            offering = offerings.get(item.offering_id)
            if offering is None or (offering.amc_requirement or "none") == "none":
                continue
            built_options: list[QuotationAmcOptionResponse] = []
            for opt, plan, terms in options_by_offering.get(offering.id, []):
                price_dec, amc_start, amc_end = quote_amc(terms, item, base_start, quote.currency)
                built_options.append(
                    QuotationAmcOptionResponse(
                        plan_id=plan.id,
                        code=plan.code,
                        name=plan.name,
                        is_default=opt.is_default,
                        price=Money(amount=as_float(price_dec), currency=quote.currency),
                        start_date=amc_start,
                        end_date=amc_end,
                        term_months=terms.term_months,
                        billing_period=terms.billing_period,
                        summary=summarize_amc_terms(terms, labels_by_list),
                    )
                )
            lines_out.append(
                QuotationAmcChoiceLineResponse(
                    quotation_line_no=item.line_no,
                    offering_id=offering.id,
                    offering_name=offering.name,
                    description=item.description,
                    quantity=float(item.quantity),
                    line_value=Money(amount=as_float(to_decimal(item.net_price)), currency=quote.currency),
                    requirement=offering.amc_requirement,  # type: ignore[arg-type]
                    options=built_options,
                )
            )
        return QuotationAmcChoicesResponse(lines=lines_out)
