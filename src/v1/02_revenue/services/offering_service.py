from datetime import date
import uuid
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AmcOptionsInvalidError, DuplicateCodeError, FinanceServiceUnavailableError, OfferingNotFoundError, OfferingTermsInvalidError,
)
from finance.errors import TaxConfigError
from finance.money import as_float
from finance.tax.snapshot import ConfigSnapshot
from models.offering import Offering
from schemas.common import Money, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.offering import (
    Inclusion,
    OfferingAmcOptionResponse,
    OfferingCreate,
    OfferingResponse,
    OfferingUpdate,
    SellingTerms,
)
from schemas.opportunity import VerticalRef
from services.amc_plans import load_offering_amc_options
from services.tax_service import legacy_rate, tax_snapshot


def _gst_rate(offering: Offering, snapshot: Optional[ConfigSnapshot]) -> Optional[float]:
    """The category's rate today, or the legacy percentage; None when the offering has neither."""
    if offering.tax_category_code and snapshot is not None:
        entry = snapshot.find("category", offering.tax_category_code)
        rate_code = entry.data.rate if entry else None  # type: ignore[attr-defined]
        rate_entry = snapshot.find("rate", rate_code) if rate_code else None
        return as_float(rate_entry.data.percent) if rate_entry else None  # type: ignore[attr-defined]
    parsed = legacy_rate(offering.gst_code)
    return as_float(parsed) if parsed is not None else None


async def _snapshot_if_needed(session: AsyncSession, org_id: uuid.UUID, offerings: Iterable[Offering]) -> Optional[ConfigSnapshot]:
    """The tax setup, to show category rates; None when no offering has a category or Money can't be reached
    (the rate is shown blank rather than the list failing)."""
    if not any(offering.tax_category_code for offering in offerings):
        return None
    try:
        return await tax_snapshot(org_id, date.today())
    except FinanceServiceUnavailableError:
        return None


def format_offering_response(
    offering: Offering,
    snapshot: Optional[ConfigSnapshot] = None,
    amc_options: Optional[list[OfferingAmcOptionResponse]] = None,
) -> OfferingResponse:
    price = Money(amount=float(offering.list_price or 0), currency="INR")
    gst_rate = _gst_rate(offering, snapshot)
    valid_units = {"project", "hour", "month", "unit"}
    unit = offering.unit if offering.unit in valid_units else "project"

    return OfferingResponse(
        id=offering.id,
        code=offering.code,
        name=offering.name,
        vertical=VerticalRef(id=offering.vertical_id, name="Vertical") if offering.vertical_id else None,
        sac_code=offering.sac_code or None,
        tax_category_code=offering.tax_category_code,
        gst_rate=gst_rate,
        unit=unit,
        billing_model=offering.billing_model,
        list_price=price,
        default_work_template_code=offering.default_work_template_code,
        fulfilment=offering.fulfilment or "none",
        product_line=offering.product_line,
        amc_requirement=(offering.amc_requirement or "none"),  # type: ignore[arg-type]
        amc_options=amc_options if amc_options is not None else [],
        status=offering.status,
        billing_period=offering.billing_period,
        bill_timing=offering.bill_timing,
        prorate_first_period=offering.prorate_first_period,
        minimum_term_periods=offering.minimum_term_periods,
        notice_days=offering.notice_days,
        fee_type=offering.fee_type or "fixed",
        fee_percent=float(offering.fee_percent) if offering.fee_percent is not None else None,
        minimum_fee=Money(amount=float(offering.minimum_fee), currency="INR") if offering.minimum_fee is not None else None,
        inclusions=[Inclusion.model_validate(item) for item in offering.inclusions or []],
    )


# Terms that only an ongoing (recurring) offering has; cleared when it stops being one.
RECURRING_ONLY = ("billing_period", "bill_timing", "prorate_first_period", "minimum_term_periods", "notice_days", "inclusions")
TERM_FIELDS = (*RECURRING_ONLY, "fee_percent", "minimum_fee")


def _set_terms(offering: Offering, payload: SellingTerms, fields: Iterable[str]) -> None:
    """Copies the named selling terms from the request onto the offering."""
    for name in fields:
        value = getattr(payload, name)
        if name == "minimum_fee":
            value = value.amount if value is not None else None
        elif name == "inclusions":
            value = [item.model_dump(exclude_none=True) for item in value] if value else None
        setattr(offering, name, value)


def _settle_terms(offering: Offering) -> None:
    """Fills a recurring offering's defaults and refuses terms that don't fit together."""
    recurring = offering.billing_model == "recurring"
    if not recurring:
        for name in RECURRING_ONLY:
            if getattr(offering, name) not in (None, []):
                raise OfferingTermsInvalidError(name, "Only an ongoing (recurring) offering has this term.")
        if offering.fee_type != "fixed":
            raise OfferingTermsInvalidError("fee_type", "Only an ongoing (recurring) offering is billed on the client's spend.")
    else:
        offering.billing_period = offering.billing_period or "month"
        offering.bill_timing = offering.bill_timing or "advance"
        if offering.prorate_first_period is None:
            offering.prorate_first_period = True
    if offering.fee_type == "percent_of_spend" and offering.fee_percent is None:
        raise OfferingTermsInvalidError("fee_percent", "Say what percentage of the spend is charged.")
    if offering.fee_type != "percent_of_spend":
        for name in ("fee_percent", "minimum_fee"):
            if getattr(offering, name) is not None:
                raise OfferingTermsInvalidError(name, "Only a fee charged as a percentage of spend has this.")
    task_keys = [item["task_key"] for item in offering.inclusions or [] if item.get("task_key")]
    if len(task_keys) != len(set(task_keys)):
        raise OfferingTermsInvalidError("inclusions", "Two inclusions name the same repeating task.")


def _check_category(snapshot: ConfigSnapshot, code: Optional[str]) -> None:
    """A category an offering may default to: it exists and, when taxable, has a rate."""
    if not code:
        return
    category = snapshot.category(code)
    if category.treatment == "taxable" and category.rate is None:
        raise TaxConfigError("TAX_CATEGORY_RATE_MISSING", f"Category {code} has no rate.")


class OfferingService:
    @staticmethod
    async def list_offerings(
        session: AsyncSession,
        org_id: uuid.UUID,
        vertical_id: Optional[uuid.UUID] = None,
        status: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
    ) -> PageResponse[OfferingResponse]:
        query = select(Offering).where(Offering.organization_id == org_id)
        if vertical_id:
            query = query.where(Offering.vertical_id == vertical_id)
        if status:
            query = query.where(Offering.status == status)

        if cursor:
            c_data = decode_cursor(cursor)
            if "last_code" in c_data:
                query = query.where(Offering.code > c_data["last_code"])

        query = query.order_by(Offering.code.asc()).limit(limit + 1)
        result = await session.execute(query)
        rows = list(result.scalars().all())

        has_more = len(rows) > limit
        data_rows = rows[:limit]

        next_cursor = None
        if has_more and data_rows:
            next_cursor = encode_cursor({"last_code": data_rows[-1].code})

        snapshot = await _snapshot_if_needed(session, org_id, data_rows)
        amc_map = await load_offering_amc_options(session, [o.id for o in data_rows])
        return PageResponse(
            data=[format_offering_response(o, snapshot, amc_map.get(o.id, [])) for o in data_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    @staticmethod
    async def create_offering(
        session: AsyncSession,
        org_id: uuid.UUID,
        payload: OfferingCreate,
    ) -> OfferingResponse:
        existing = await session.execute(
            select(Offering).where(Offering.organization_id == org_id, Offering.code == payload.code.strip().upper())
        )
        if existing.scalars().first():
            raise DuplicateCodeError(payload.code)
        snapshot = await tax_snapshot(org_id, date.today())
        _check_category(snapshot, payload.tax_category_code)

        offering = Offering(
            organization_id=org_id,
            vertical_id=payload.vertical_id,
            code=payload.code.strip().upper(),
            name=payload.name,
            sac_code=payload.sac_code,
            gst_code=str(payload.gst_rate) if payload.gst_rate is not None else None,
            tax_category_code=payload.tax_category_code,
            unit=payload.unit,
            billing_model=payload.billing_model,
            list_price=payload.list_price.amount if payload.list_price else None,
            default_work_template_code=payload.default_work_template_code,
            fulfilment=payload.fulfilment,
            product_line=payload.product_line,
            fee_type=payload.fee_type,
            status="active",
        )
        _set_terms(offering, payload, TERM_FIELDS)
        _settle_terms(offering)
        session.add(offering)
        await session.flush()
        return format_offering_response(offering, snapshot)

    @staticmethod
    async def get_offering(
        session: AsyncSession,
        offering_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> OfferingResponse:
        res = await session.execute(
            select(Offering).where(Offering.id == offering_id, Offering.organization_id == org_id)
        )
        offering = res.scalars().first()
        if not offering:
            raise OfferingNotFoundError(str(offering_id))
        amc_map = await load_offering_amc_options(session, [offering.id])
        return format_offering_response(
            offering,
            await _snapshot_if_needed(session, org_id, [offering]),
            amc_map.get(offering.id, []),
        )

    @staticmethod
    async def update_offering(
        session: AsyncSession,
        offering_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: OfferingUpdate,
    ) -> OfferingResponse:
        offering = (
            await session.execute(select(Offering).where(Offering.id == offering_id, Offering.organization_id == org_id))
        ).scalars().first()
        if not offering:
            raise OfferingNotFoundError(str(offering_id))
        if payload.fulfilment is not None:
            offering.fulfilment = payload.fulfilment
        if "product_line" in payload.model_fields_set:
            if payload.product_line == "amc" and (offering.amc_requirement or "none") != "none":
                raise AmcOptionsInvalidError(
                    "Clear AMC options before switching an offering to product line 'amc'.",
                    field="product_line",
                )
            offering.product_line = payload.product_line
        if "tax_category_code" in payload.model_fields_set:
            code = (payload.tax_category_code or "").strip() or None
            _check_category(await tax_snapshot(org_id, date.today()), code)
            offering.tax_category_code = code
            offering.gst_code = None  # a chosen (or cleared) category replaces any legacy rate
        if "sac_code" in payload.model_fields_set:
            offering.sac_code = (payload.sac_code or "").strip() or None
        _update_selling(offering, payload)
        await session.flush()
        amc_map = await load_offering_amc_options(session, [offering.id])
        return format_offering_response(
            offering,
            await _snapshot_if_needed(session, org_id, [offering]),
            amc_map.get(offering.id, []),
        )


def _update_selling(offering: Offering, payload: OfferingUpdate) -> None:
    """Price, billing model, template and selling terms (Q-R19: quotations already made keep theirs)."""
    sent = payload.model_fields_set
    if payload.unit is not None:
        offering.unit = payload.unit
    if payload.list_price is not None:
        offering.list_price = payload.list_price.amount
    if "default_work_template_code" in sent:
        offering.default_work_template_code = (payload.default_work_template_code or "").strip() or None
    if payload.billing_model is not None and payload.billing_model != offering.billing_model:
        offering.billing_model = payload.billing_model
        if payload.billing_model != "recurring":
            # No longer sold as ongoing work: its recurring terms go unless the request sets them.
            for name in RECURRING_ONLY:
                if name not in sent:
                    setattr(offering, name, None)
            if "fee_type" not in sent:
                offering.fee_type = "fixed"
                offering.fee_percent = None
                offering.minimum_fee = None
    if payload.fee_type is not None:
        offering.fee_type = payload.fee_type
        if payload.fee_type != "percent_of_spend":
            for name in ("fee_percent", "minimum_fee"):
                if name not in sent:
                    setattr(offering, name, None)
    _set_terms(offering, payload, [name for name in TERM_FIELDS if name in sent])
    _settle_terms(offering)
