"""AMC plan catalogue, versioned terms validation, and lifecycle."""

import uuid
from typing import Optional

from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcPlanNotFoundError,
    AmcPlanOfferingInvalidError,
    AmcPlanTermsInvalidError,
    DuplicateCodeError,
    PreconditionRequiredError,
    VersionConflictError,
)
from models.amc import AmcPlan, AmcPlanVersion, AmcSettingsItem
from models.offering import Offering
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
)
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from services.amc_settings import AmcSettingsService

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
                used_by_offerings=0,
                active_amcs=0,
            )
        )
    return out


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
