"""
Subscriptions service: manual, copied client services, and mirrored contract terms
(Money plan phase 5, step 5.3).

Contract-term subscriptions (`source == "contract_term"`) are read-only in Money (P5-a):
any edit or lifecycle change returns 409 telling the user to change it on the contract.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ChargeAlreadyBilledError,
    ChargeNotFoundError,
    ClientNotFoundError,
    SubscriptionNotFoundError,
    SubscriptionReadOnlyError,
    SubscriptionStateError,
    ValidationFailedError,
    VendorNotFoundError,
)
from finance.money import ZERO, round_money, to_decimal
from finance.recurring import (
    add_months,
    apply_uplift,
    bill_date_for_period,
    is_recurring_period,
    monthly_value,
    period_bounds,
    period_containing,
    period_length_months,
)
from models.customer import Customer
from models.recurring import (
    RecurringBill,
    RecurringBillLine,
    Subscription,
    SubscriptionCharge,
    SubscriptionItem,
    SubscriptionPeriod,
)
from models.vendor import Vendor
from schemas.common import PageResponse
from schemas.recurring import (
    LinkedRecurringBillLineOut,
    SubscriptionCancelRequest,
    SubscriptionChargeCreate,
    SubscriptionChargeOut,
    SubscriptionCreate,
    SubscriptionDetailResponse,
    SubscriptionItemInput,
    SubscriptionItemOut,
    SubscriptionMarginSummary,
    SubscriptionPeriodOut,
    SubscriptionRenewRequest,
    SubscriptionResponse,
    SubscriptionUpdate,
)
from services.list_search import contains
from services.pagination import paginate
from services.versioning import check_version

CONTRACT_TERM_SOURCE = "contract_term"


def _ensure_mutable(sub: Subscription) -> None:
    if sub.source == CONTRACT_TERM_SOURCE:
        raise SubscriptionReadOnlyError("This subscription comes from a contract; change it on the contract.")


def _validate_billing_rules(billing: str, period: str, items_count: int) -> None:
    if billing == "invoice":
        if items_count < 1:
            raise ValidationFailedError("items", "An invoiced subscription needs at least one item.")
        if not is_recurring_period(period):
            raise ValidationFailedError("period", "An invoiced subscription needs a recurring period (month, quarter, half_year, year).")


async def _ensure_customer(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> Customer:
    row = await session.get(Customer, customer_id)
    if row is None or row.organization_id != org_id:
        raise ClientNotFoundError(str(customer_id))
    return row


async def _ensure_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: Optional[uuid.UUID]) -> Optional[Vendor]:
    if vendor_id is None:
        return None
    row = await session.get(Vendor, vendor_id)
    if row is None or row.organization_id != org_id:
        raise VendorNotFoundError(str(vendor_id))
    return row


async def _load(session: AsyncSession, org_id: uuid.UUID, subscription_id: uuid.UUID) -> Subscription:
    row = await session.get(Subscription, subscription_id)
    if row is None or row.organization_id != org_id:
        raise SubscriptionNotFoundError(str(subscription_id))
    return row


def _items_total(items: list[SubscriptionItem], currency: str) -> Decimal:
    total = ZERO
    for item in items:
        total += to_decimal(item.quantity) * to_decimal(item.unit_price)
    return round_money(total, currency)


def _subscription_period_amount(sub: Subscription, items: list[SubscriptionItem]) -> Decimal:
    if items:
        return _items_total(items, sub.currency)
    attrs = sub.attributes or {}
    if sub.source == CONTRACT_TERM_SOURCE and attrs.get("fee_type") == "percent_of_spend":
        return round_money(to_decimal(attrs.get("minimum_fee")), sub.currency)
    return ZERO


def _subscription_mrr(sub: Subscription, items: list[SubscriptionItem]) -> Decimal:
    if sub.billing == "none":
        return ZERO
    attrs = sub.attributes or {}
    if sub.source == CONTRACT_TERM_SOURCE and attrs.get("fee_type") == "spend_rebill":
        return ZERO
    return round_money(monthly_value(_subscription_period_amount(sub, items), sub.period), sub.currency)


def _replace_items(session: AsyncSession, sub_id: uuid.UUID, items: list[SubscriptionItemInput]) -> list[SubscriptionItem]:
    created: list[SubscriptionItem] = []
    for idx, item in enumerate(items, start=1):
        row = SubscriptionItem(
            subscription_id=sub_id,
            line_no=idx,
            offering_id=item.offering_id,
            description=item.description,
            hsn_sac=item.hsn_sac,
            quantity=to_decimal(item.quantity),
            unit_price=to_decimal(item.unit_price),
            tax_category_code=item.tax_category_code,
        )
        session.add(row)
        created.append(row)
    return created


async def _to_summary(
    session: AsyncSession,
    sub: Subscription,
    *,
    customer_name: Optional[str] = None,
    vendor_name: Optional[str] = None,
    items: Optional[list[SubscriptionItem]] = None,
    warnings: Optional[list[str]] = None,
) -> SubscriptionResponse:
    if items is None:
        items = list(
            (await session.execute(
                select(SubscriptionItem)
                .where(SubscriptionItem.subscription_id == sub.id)
                .order_by(SubscriptionItem.line_no)
            )).scalars().all()
        )
    if customer_name is None:
        customer_name = await session.scalar(select(Customer.name).where(Customer.id == sub.customer_id))
    if vendor_name is None and sub.vendor_id is not None:
        vendor_name = await session.scalar(select(Vendor.name).where(Vendor.id == sub.vendor_id))
    period_amt = _subscription_period_amount(sub, items)
    mrr = _subscription_mrr(sub, items)
    return SubscriptionResponse(
        id=sub.id,
        organization_id=sub.organization_id,
        customer_id=sub.customer_id,
        customer_name=customer_name,
        source=sub.source,
        contract_id=sub.contract_id,
        vendor_id=sub.vendor_id,
        vendor_name=vendor_name,
        category=sub.category,
        name=sub.name,
        reference_no=sub.reference_no,
        managed_by=sub.managed_by,
        billing=sub.billing,
        currency=sub.currency,
        period=sub.period,
        bill_timing=sub.bill_timing,
        prorate_first_period=sub.prorate_first_period,
        start_date=sub.start_date,
        end_date=sub.end_date,
        next_bill_date=sub.next_bill_date,
        billed_through=sub.billed_through,
        renewal_date=sub.renewal_date,
        auto_renew=sub.auto_renew,
        reminder_days=sub.reminder_days,
        renewal_reminded_for=sub.renewal_reminded_for,
        uplift_percent=to_decimal(sub.uplift_percent),
        minimum_term_periods=sub.minimum_term_periods,
        notice_days=sub.notice_days,
        cost_amount=to_decimal(sub.cost_amount) if sub.cost_amount is not None else None,
        cost_period=sub.cost_period,
        status=sub.status,
        attributes=sub.attributes,
        notes=sub.notes,
        owner_user_id=sub.owner_user_id,
        version=sub.version,
        created_at=sub.created_at,
        updated_at=sub.updated_at,
        monthly_value=mrr,
        period_amount=period_amt,
        warnings=warnings or [],
    )


async def _to_detail(
    session: AsyncSession,
    sub: Subscription,
    *,
    warnings: Optional[list[str]] = None,
    has_ledger_access: bool = False,
    ledger_totals: Optional[tuple[Decimal, Decimal]] = None,
) -> SubscriptionDetailResponse:
    items = list(
        (await session.execute(
            select(SubscriptionItem)
            .where(SubscriptionItem.subscription_id == sub.id)
            .order_by(SubscriptionItem.line_no)
        )).scalars().all()
    )
    periods = list(
        (await session.execute(
            select(SubscriptionPeriod)
            .where(SubscriptionPeriod.subscription_id == sub.id)
            .order_by(SubscriptionPeriod.period_start.desc())
        )).scalars().all()
    )
    charges = list(
        (await session.execute(
            select(SubscriptionCharge)
            .where(SubscriptionCharge.subscription_id == sub.id)
            .order_by(SubscriptionCharge.created_at.desc())
        )).scalars().all()
    )
    rb_rows = (
        await session.execute(
            select(RecurringBillLine, RecurringBill, Vendor.name)
            .join(RecurringBill, RecurringBill.id == RecurringBillLine.recurring_bill_id)
            .outerjoin(Vendor, Vendor.id == RecurringBill.vendor_id)
            .where(
                RecurringBill.organization_id == sub.organization_id,
                RecurringBillLine.subscription_id == sub.id,
            )
            .order_by(RecurringBill.name, RecurringBillLine.line_no)
        )
    ).all()
    linked_lines: list[LinkedRecurringBillLineOut] = []
    linked_cost_monthly = ZERO
    for line, rb, v_name in rb_rows:
        line_total = to_decimal(line.quantity) * to_decimal(line.unit_price)
        m_amt = round_money(monthly_value(line_total, rb.period), rb.currency)
        if rb.status == "active" and rb.currency == sub.currency:
            linked_cost_monthly += m_amt
        linked_lines.append(
            LinkedRecurringBillLineOut(
                recurring_bill_id=rb.id,
                recurring_bill_name=rb.name,
                recurring_bill_status=rb.status,
                recurring_bill_period=rb.period,
                vendor_id=rb.vendor_id,
                vendor_name=v_name,
                currency=rb.currency,
                line_id=line.id,
                description=line.description,
                quantity=to_decimal(line.quantity),
                unit_price=to_decimal(line.unit_price),
                monthly_amount=m_amt,
            )
        )

    summary = await _to_summary(session, sub, items=items, warnings=warnings)
    expected_cost_monthly: Optional[Decimal] = None
    if sub.cost_amount is not None:
        cost_period = sub.cost_period or sub.period
        expected_cost_monthly = round_money(monthly_value(to_decimal(sub.cost_amount), cost_period), sub.currency)

    ledger_inc: Optional[Decimal] = None
    ledger_exp: Optional[Decimal] = None
    ledger_margin: Optional[Decimal] = None
    if has_ledger_access and ledger_totals is not None:
        ledger_inc, ledger_exp = ledger_totals
        ledger_margin = round_money(ledger_inc - ledger_exp, sub.currency)

    margin_summary = SubscriptionMarginSummary(
        currency=sub.currency,
        expected_revenue_monthly=summary.monthly_value,
        expected_cost_monthly=expected_cost_monthly,
        linked_bill_cost_monthly=round_money(linked_cost_monthly, sub.currency),
        ledger_income=ledger_inc,
        ledger_expense=ledger_exp,
        ledger_margin=ledger_margin,
        has_ledger_access=has_ledger_access,
    )
    return SubscriptionDetailResponse(
        **summary.model_dump(),
        items=[SubscriptionItemOut.model_validate(i) for i in items],
        periods=[SubscriptionPeriodOut.model_validate(p) for p in periods],
        charges=[SubscriptionChargeOut.model_validate(c) for c in charges],
        linked_recurring_bill_lines=linked_lines,
        margin_summary=margin_summary,
    )


async def list_subscriptions(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    customer_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    source: Optional[str] = None,
    billing: Optional[str] = None,
    category: Optional[str] = None,
    vendor_id: Optional[uuid.UUID] = None,
    renewal_within: Optional[int] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[SubscriptionResponse]:
    query = select(Subscription).where(Subscription.organization_id == org_id)
    if customer_id is not None:
        query = query.where(Subscription.customer_id == customer_id)
    if status:
        query = query.where(Subscription.status == status)
    if source:
        query = query.where(Subscription.source == source)
    if billing:
        query = query.where(Subscription.billing == billing)
    if category:
        query = query.where(func.lower(Subscription.category) == category.strip().lower())
    if vendor_id is not None:
        query = query.where(Subscription.vendor_id == vendor_id)
    if renewal_within is not None:
        today = date.today()
        cutoff = today + timedelta(days=renewal_within)
        query = query.where(
            Subscription.renewal_date.is_not(None),
            Subscription.renewal_date >= today,
            Subscription.renewal_date <= cutoff,
        )
    if q and q.strip():
        term = q.strip().lower()
        query = query.where(
            contains(
                term,
                Subscription.name,
                func.coalesce(Subscription.reference_no, ""),
                func.coalesce(Subscription.category, ""),
            )
        )

    rows, meta = await paginate(
        session, query, Subscription, limit, cursor, order_by=Subscription.created_at, descending=True, page=page
    )
    if not rows:
        return PageResponse(data=[], page=meta)

    sub_ids = [r.id for r in rows]
    cust_ids = {r.customer_id for r in rows}
    vend_ids = {r.vendor_id for r in rows if r.vendor_id is not None}

    items_map: dict[uuid.UUID, list[SubscriptionItem]] = {sid: [] for sid in sub_ids}
    for item in (await session.execute(
        select(SubscriptionItem).where(SubscriptionItem.subscription_id.in_(sub_ids)).order_by(SubscriptionItem.line_no)
    )).scalars().all():
        items_map[item.subscription_id].append(item)

    cust_names = dict(
        (await session.execute(select(Customer.id, Customer.name).where(Customer.id.in_(cust_ids)))).all()
    )
    vend_names: dict[uuid.UUID, str] = {}
    if vend_ids:
        vend_names = dict(
            (await session.execute(select(Vendor.id, Vendor.name).where(Vendor.id.in_(vend_ids)))).all()
        )

    data = [
        await _to_summary(
            session,
            row,
            customer_name=cust_names.get(row.customer_id),
            vendor_name=vend_names.get(row.vendor_id) if row.vendor_id else None,
            items=items_map[row.id],
        )
        for row in rows
    ]
    return PageResponse(data=data, page=meta)


async def get_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    *,
    has_ledger_access: bool = False,
    ledger_totals: Optional[tuple[Decimal, Decimal]] = None,
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    return await _to_detail(session, sub, has_ledger_access=has_ledger_access, ledger_totals=ledger_totals)


async def create_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: SubscriptionCreate,
) -> SubscriptionDetailResponse:
    if payload.billing == "contract":
        raise ValidationFailedError("billing", "Manual subscriptions cannot use 'contract' billing.")
    _validate_billing_rules(payload.billing, payload.period, len(payload.items))
    await _ensure_customer(session, org_id, payload.customer_id)
    await _ensure_vendor(session, org_id, payload.vendor_id)

    next_bill = payload.next_bill_date
    if payload.billing == "invoice" and next_bill is None and payload.start_date is not None:
        today = date.today()
        if payload.start_date < today:
            p_start, p_end = period_containing(payload.start_date, today, payload.period)
        else:
            p_start, p_end = period_bounds(payload.start_date, payload.period, anchor_day=payload.start_date.day)
        next_bill = bill_date_for_period(p_start, p_end, payload.bill_timing)

    sub = Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        customer_id=payload.customer_id,
        source="manual",
        vendor_id=payload.vendor_id,
        category=payload.category,
        name=payload.name,
        reference_no=payload.reference_no,
        managed_by=payload.managed_by,
        billing=payload.billing,
        currency=payload.currency,
        period=payload.period,
        bill_timing=payload.bill_timing,
        prorate_first_period=payload.prorate_first_period,
        start_date=payload.start_date,
        end_date=payload.end_date,
        next_bill_date=next_bill,
        renewal_date=payload.renewal_date,
        auto_renew=payload.auto_renew,
        reminder_days=payload.reminder_days,
        uplift_percent=to_decimal(payload.uplift_percent),
        minimum_term_periods=payload.minimum_term_periods,
        notice_days=payload.notice_days,
        cost_amount=to_decimal(payload.cost_amount) if payload.cost_amount is not None else None,
        cost_period=payload.cost_period,
        status="active",
        attributes=payload.attributes,
        notes=payload.notes,
        owner_user_id=payload.owner_user_id,
        version=1,
        created_by=user_id,
    )
    session.add(sub)
    await session.flush()
    _replace_items(session, sub.id, payload.items)
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub)


async def update_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    payload: SubscriptionUpdate,
    if_match: Optional[str],
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    check_version(if_match, sub.version)

    changes = payload.model_dump(exclude_unset=True)
    if "vendor_id" in changes:
        await _ensure_vendor(session, org_id, changes["vendor_id"])

    new_items = changes.pop("items", None)
    if new_items is not None:
        items_count = len(payload.items or [])
    else:
        items_count = int(await session.scalar(
            select(func.count()).select_from(SubscriptionItem).where(SubscriptionItem.subscription_id == sub.id)
        ) or 0)

    new_billing = changes.get("billing", sub.billing)
    new_period = changes.get("period", sub.period)
    _validate_billing_rules(new_billing, new_period, items_count)

    old_renewal = sub.renewal_date
    for field, value in changes.items():
        if field in ("cost_amount", "uplift_percent") and value is not None:
            setattr(sub, field, to_decimal(value))
        else:
            setattr(sub, field, value)

    if "renewal_date" in changes and sub.renewal_date != old_renewal:
        sub.renewal_reminded_for = None

    if new_items is not None:
        existing_items = (
            await session.execute(select(SubscriptionItem).where(SubscriptionItem.subscription_id == sub.id))
        ).scalars().all()
        for existing in existing_items:
            await session.delete(existing)
        await session.flush()
        _replace_items(session, sub.id, payload.items or [])

    sub.version += 1
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub)


async def pause_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    if sub.status != "active":
        raise SubscriptionStateError("INVALID_STATE", f"Only active subscriptions can be paused (current: '{sub.status}').")
    sub.status = "paused"
    sub.version += 1
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub)


async def resume_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    if sub.status != "paused":
        raise SubscriptionStateError("INVALID_STATE", f"Only paused subscriptions can be resumed (current: '{sub.status}').")
    sub.status = "active"
    if (
        sub.billing == "invoice"
        and is_recurring_period(sub.period)
        and sub.next_bill_date is not None
    ):
        today = date.today()
        if sub.next_bill_date < today:
            anchor = sub.start_date or sub.next_bill_date
            cur_start, cur_end = period_containing(anchor, today, sub.period)
            if sub.end_date is not None and cur_start > sub.end_date:
                sub.next_bill_date = None
                sub.status = "expired"
            else:
                sub.billed_through = cur_start - timedelta(days=1)
                sub.next_bill_date = bill_date_for_period(cur_start, cur_end, sub.bill_timing)
    sub.version += 1
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub)


async def cancel_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    payload: SubscriptionCancelRequest,
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    if sub.status == "cancelled":
        raise SubscriptionStateError("INVALID_STATE", "Subscription is already cancelled.")

    today = date.today()
    effective_end = payload.end_date or today
    warnings: list[str] = []

    if sub.notice_days and (effective_end - today).days < sub.notice_days:
        warnings.append(
            f"End date {effective_end.isoformat()} is within the {sub.notice_days}-day notice period."
        )
    if sub.minimum_term_periods and sub.start_date:
        months = period_length_months(sub.period)
        if months is not None:
            min_end = add_months(sub.start_date, sub.minimum_term_periods * months, anchor_day=sub.start_date.day) - timedelta(days=1)
            if effective_end < min_end:
                warnings.append(
                    f"End date {effective_end.isoformat()} is before the minimum term ends on {min_end.isoformat()}."
                )

    sub.end_date = effective_end
    sub.status = "cancelled"
    if payload.reason:
        sub.notes = f"{sub.notes}\nCancelled: {payload.reason}".strip() if sub.notes else f"Cancelled: {payload.reason}"
    sub.version += 1
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub, warnings=warnings)


async def renew_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    payload: SubscriptionRenewRequest,
) -> SubscriptionDetailResponse:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    if sub.status == "cancelled":
        raise SubscriptionStateError("INVALID_STATE", "Cancelled subscriptions cannot be renewed.")

    months = period_length_months(sub.period)
    if months is None:
        raise ValidationFailedError("period", "Only recurring periods (month, quarter, half_year, year) can be renewed.")

    if sub.renewal_date is not None:
        sub.renewal_date = add_months(sub.renewal_date, months, anchor_day=sub.renewal_date.day)
    if sub.end_date is not None:
        sub.end_date = add_months(sub.end_date, months, anchor_day=sub.end_date.day)
    sub.renewal_reminded_for = None

    uplift = payload.uplift_percent if payload.uplift_percent is not None else to_decimal(sub.uplift_percent)
    if payload.apply_uplift and uplift > ZERO:
        items = (
            await session.execute(select(SubscriptionItem).where(SubscriptionItem.subscription_id == sub.id))
        ).scalars().all()
        for item in items:
            item.unit_price = apply_uplift(to_decimal(item.unit_price), uplift, sub.currency)

    if sub.status == "expired":
        sub.status = "active"
        if sub.billing == "invoice" and is_recurring_period(sub.period) and sub.next_bill_date is None:
            if sub.billed_through is not None:
                next_start = sub.billed_through + timedelta(days=1)
                anchor_day = sub.start_date.day if sub.start_date else next_start.day
                p_start, p_end = period_bounds(next_start, sub.period, anchor_day=anchor_day)
            else:
                today = date.today()
                base_start = sub.start_date or today
                if base_start < today:
                    p_start, p_end = period_containing(base_start, today, sub.period)
                else:
                    p_start, p_end = period_bounds(base_start, sub.period, anchor_day=base_start.day)
            sub.next_bill_date = bill_date_for_period(p_start, p_end, sub.bill_timing)
    sub.version += 1
    await session.commit()
    await session.refresh(sub)
    return await _to_detail(session, sub)


async def add_charge(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    subscription_id: uuid.UUID,
    payload: SubscriptionChargeCreate,
) -> SubscriptionChargeOut:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    charge = SubscriptionCharge(
        id=uuid.uuid4(),
        subscription_id=sub.id,
        offering_id=payload.offering_id,
        description=payload.description,
        quantity=to_decimal(payload.quantity),
        unit_price=to_decimal(payload.unit_price),
        tax_category_code=payload.tax_category_code,
        created_by=user_id,
    )
    session.add(charge)
    await session.commit()
    await session.refresh(charge)
    return SubscriptionChargeOut.model_validate(charge)


async def remove_charge(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    charge_id: uuid.UUID,
) -> None:
    sub = await _load(session, org_id, subscription_id)
    _ensure_mutable(sub)
    charge = await session.get(SubscriptionCharge, charge_id)
    if charge is None or charge.subscription_id != sub.id:
        raise ChargeNotFoundError(str(charge_id))
    if charge.period_id is not None:
        raise ChargeAlreadyBilledError()
    await session.delete(charge)
    await session.commit()
