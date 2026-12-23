"""
Recurring bills CRUD, lifecycle, manual run-now, and background runner
(Money plan phase 5, step 5.7, P5-h).

Every run claims a `recurring_bill_runs` row (unique `(recurring_bill_id, period_start)`) first,
then creates a **draft** bill (`submit=False`) via `bill_service.create_bill` with
`vendor_invoice_no=None` and `subscription_id` copied onto each line. Approval and posting use
the normal bills workflow.
"""
from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import (
    RecurringBillNotFoundError,
    RecurringBillStateError,
    SubscriptionNotFoundError,
    ValidationFailedError,
    VendorNotFoundError,
)
from finance.money import ZERO, round_money, to_decimal
from finance.recurring import is_recurring_period, period_bounds
from models.recurring import RecurringBill, RecurringBillLine, RecurringBillRun, Subscription
from models.vendor import Vendor
from schemas.bill import BillCreate, BillLineInput
from schemas.common import PageResponse
from schemas.recurring import (
    RecurringBillCreate,
    RecurringBillDetailResponse,
    RecurringBillLineInput,
    RecurringBillLineOut,
    RecurringBillResponse,
    RecurringBillRunOut,
    RecurringBillUpdate,
)
from services import bill_service
from services.list_search import contains
from services.pagination import paginate
from services.versioning import check_version

logger = logging.getLogger("finance.recurring_bills")

SYSTEM_USER_ID = uuid.UUID(int=0)


async def _ensure_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> Vendor:
    row = await session.get(Vendor, vendor_id)
    if row is None or row.organization_id != org_id:
        raise VendorNotFoundError(str(vendor_id))
    return row


async def _validate_lines(session: AsyncSession, org_id: uuid.UUID, lines: list[RecurringBillLineInput]) -> None:
    for idx, line in enumerate(lines):
        if line.ledger_account_id is None and line.expense_category_id is None:
            raise ValidationFailedError(f"lines[{idx}]", "choose an account or expense category")
    sub_ids = {line.subscription_id for line in lines if line.subscription_id is not None}
    if not sub_ids:
        return
    found = set(
        (await session.execute(
            select(Subscription.id).where(Subscription.organization_id == org_id, Subscription.id.in_(sub_ids))
        )).scalars().all()
    )
    missing = sub_ids - found
    if missing:
        raise SubscriptionNotFoundError(str(next(iter(missing))))


def _replace_lines(session: AsyncSession, rb_id: uuid.UUID, lines: list[RecurringBillLineInput]) -> list[RecurringBillLine]:
    created: list[RecurringBillLine] = []
    for idx, line in enumerate(lines, start=1):
        row = RecurringBillLine(
            recurring_bill_id=rb_id,
            line_no=idx,
            ledger_account_id=line.ledger_account_id,
            expense_category_id=line.expense_category_id,
            description=line.description,
            hsn_sac=line.hsn_sac,
            quantity=to_decimal(line.quantity),
            unit_price=to_decimal(line.unit_price),
            tax_category_code=line.tax_category_code,
            itc_claimable=line.itc_claimable,
            subscription_id=line.subscription_id,
            work_unit_id=line.work_unit_id,
            org_unit_id=line.org_unit_id,
        )
        session.add(row)
        created.append(row)
    return created


async def _load(session: AsyncSession, org_id: uuid.UUID, rb_id: uuid.UUID) -> RecurringBill:
    row = await session.get(RecurringBill, rb_id)
    if row is None or row.organization_id != org_id:
        raise RecurringBillNotFoundError(str(rb_id))
    return row


def _lines_total(lines: list[RecurringBillLine], currency: str) -> Decimal:
    total = ZERO
    for line in lines:
        total += to_decimal(line.quantity) * to_decimal(line.unit_price)
    return round_money(total, currency)


async def _to_detail(session: AsyncSession, rb: RecurringBill) -> RecurringBillDetailResponse:
    lines = list(
        (await session.execute(
            select(RecurringBillLine)
            .where(RecurringBillLine.recurring_bill_id == rb.id)
            .order_by(RecurringBillLine.line_no)
        )).scalars().all()
    )
    runs = list(
        (await session.execute(
            select(RecurringBillRun)
            .where(RecurringBillRun.recurring_bill_id == rb.id)
            .order_by(RecurringBillRun.period_start.desc())
        )).scalars().all()
    )
    vendor_name = await session.scalar(select(Vendor.name).where(Vendor.id == rb.vendor_id))
    sub_ids = {l.subscription_id for l in lines if l.subscription_id is not None}
    sub_names: dict[uuid.UUID, str] = {}
    if sub_ids:
        sub_names = dict(
            (await session.execute(select(Subscription.id, Subscription.name).where(Subscription.id.in_(sub_ids)))).all()
        )
    return RecurringBillDetailResponse(
        id=rb.id,
        organization_id=rb.organization_id,
        vendor_id=rb.vendor_id,
        vendor_name=vendor_name,
        name=rb.name,
        currency=rb.currency,
        period=rb.period,
        start_date=rb.start_date,
        end_date=rb.end_date,
        next_bill_date=rb.next_bill_date,
        due_days=rb.due_days,
        paid_from_account_id=rb.paid_from_account_id,
        status=rb.status,
        notes=rb.notes,
        version=rb.version,
        created_at=rb.created_at,
        updated_at=rb.updated_at,
        period_amount=_lines_total(lines, rb.currency),
        lines=[
            RecurringBillLineOut(
                id=l.id,
                line_no=l.line_no,
                ledger_account_id=l.ledger_account_id,
                expense_category_id=l.expense_category_id,
                description=l.description,
                hsn_sac=l.hsn_sac,
                quantity=to_decimal(l.quantity),
                unit_price=to_decimal(l.unit_price),
                tax_category_code=l.tax_category_code,
                itc_claimable=l.itc_claimable,
                subscription_id=l.subscription_id,
                subscription_name=sub_names.get(l.subscription_id) if l.subscription_id else None,
                work_unit_id=l.work_unit_id,
                org_unit_id=l.org_unit_id,
            )
            for l in lines
        ],
        runs=[RecurringBillRunOut.model_validate(r) for r in runs],
    )


async def list_recurring_bills(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    vendor_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[RecurringBillResponse]:
    query = select(RecurringBill).where(RecurringBill.organization_id == org_id)
    if vendor_id is not None:
        query = query.where(RecurringBill.vendor_id == vendor_id)
    if status:
        query = query.where(RecurringBill.status == status)
    if q and q.strip():
        query = query.where(contains(q.strip().lower(), RecurringBill.name))

    rows, meta = await paginate(
        session, query, RecurringBill, limit, cursor, order_by=RecurringBill.next_bill_date, descending=False, page=page
    )
    if not rows:
        return PageResponse(data=[], page=meta)

    ids = [r.id for r in rows]
    vend_ids = {r.vendor_id for r in rows}
    vendor_names = dict((await session.execute(select(Vendor.id, Vendor.name).where(Vendor.id.in_(vend_ids)))).all())
    lines_map: dict[uuid.UUID, list[RecurringBillLine]] = {i: [] for i in ids}
    for line in (await session.execute(
        select(RecurringBillLine).where(RecurringBillLine.recurring_bill_id.in_(ids))
    )).scalars().all():
        lines_map[line.recurring_bill_id].append(line)

    data = [
        RecurringBillResponse(
            id=r.id,
            organization_id=r.organization_id,
            vendor_id=r.vendor_id,
            vendor_name=vendor_names.get(r.vendor_id),
            name=r.name,
            currency=r.currency,
            period=r.period,
            start_date=r.start_date,
            end_date=r.end_date,
            next_bill_date=r.next_bill_date,
            due_days=r.due_days,
            paid_from_account_id=r.paid_from_account_id,
            status=r.status,
            notes=r.notes,
            version=r.version,
            created_at=r.created_at,
            updated_at=r.updated_at,
            period_amount=_lines_total(lines_map[r.id], r.currency),
        )
        for r in rows
    ]
    return PageResponse(data=data, page=meta)


async def get_recurring_bill(session: AsyncSession, org_id: uuid.UUID, rb_id: uuid.UUID) -> RecurringBillDetailResponse:
    return await _to_detail(session, await _load(session, org_id, rb_id))


async def create_recurring_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: RecurringBillCreate,
) -> RecurringBillDetailResponse:
    if not is_recurring_period(payload.period):
        raise ValidationFailedError("period", "Recurring bill needs a recurring period (month, quarter, half_year, year).")
    await _ensure_vendor(session, org_id, payload.vendor_id)
    await _validate_lines(session, org_id, payload.lines)

    rb = RecurringBill(
        id=uuid.uuid4(),
        organization_id=org_id,
        vendor_id=payload.vendor_id,
        name=payload.name,
        currency=payload.currency,
        period=payload.period,
        start_date=payload.start_date,
        end_date=payload.end_date,
        next_bill_date=payload.next_bill_date or payload.start_date,
        due_days=payload.due_days,
        paid_from_account_id=payload.paid_from_account_id,
        status="active",
        notes=payload.notes,
        version=1,
        created_by=user_id,
    )
    session.add(rb)
    await session.flush()
    _replace_lines(session, rb.id, payload.lines)
    await session.commit()
    await session.refresh(rb)
    return await _to_detail(session, rb)


async def update_recurring_bill(
    session: AsyncSession,
    org_id: uuid.UUID,
    rb_id: uuid.UUID,
    payload: RecurringBillUpdate,
    if_match: Optional[str],
) -> RecurringBillDetailResponse:
    rb = await _load(session, org_id, rb_id)
    check_version(if_match, rb.version)

    changes = payload.model_dump(exclude_unset=True)
    if "period" in changes and not is_recurring_period(changes["period"]):
        raise ValidationFailedError("period", "Recurring bill needs a recurring period (month, quarter, half_year, year).")
    if "vendor_id" in changes and changes["vendor_id"] is not None:
        await _ensure_vendor(session, org_id, changes["vendor_id"])
    new_lines = changes.pop("lines", None)
    if new_lines is not None:
        if not payload.lines:
            raise ValidationFailedError("lines", "At least one line is required.")
        await _validate_lines(session, org_id, payload.lines)

    for field, value in changes.items():
        setattr(rb, field, value)

    if new_lines is not None:
        existing = (
            await session.execute(select(RecurringBillLine).where(RecurringBillLine.recurring_bill_id == rb.id))
        ).scalars().all()
        for row in existing:
            await session.delete(row)
        await session.flush()
        _replace_lines(session, rb.id, payload.lines or [])

    rb.version += 1
    await session.commit()
    await session.refresh(rb)
    return await _to_detail(session, rb)


async def pause_recurring_bill(session: AsyncSession, org_id: uuid.UUID, rb_id: uuid.UUID) -> RecurringBillDetailResponse:
    rb = await _load(session, org_id, rb_id)
    if rb.status != "active":
        raise RecurringBillStateError("INVALID_STATE", f"Only active recurring bills can be paused (current: '{rb.status}').")
    rb.status = "paused"
    rb.version += 1
    await session.commit()
    await session.refresh(rb)
    return await _to_detail(session, rb)


async def resume_recurring_bill(session: AsyncSession, org_id: uuid.UUID, rb_id: uuid.UUID) -> RecurringBillDetailResponse:
    rb = await _load(session, org_id, rb_id)
    if rb.status != "paused":
        raise RecurringBillStateError("INVALID_STATE", f"Only paused recurring bills can be resumed (current: '{rb.status}').")
    rb.status = "active"
    rb.version += 1
    await session.commit()
    await session.refresh(rb)
    return await _to_detail(session, rb)


async def end_recurring_bill(
    session: AsyncSession, org_id: uuid.UUID, rb_id: uuid.UUID, end_date: Optional[date] = None
) -> RecurringBillDetailResponse:
    rb = await _load(session, org_id, rb_id)
    if rb.status == "ended":
        raise RecurringBillStateError("INVALID_STATE", "Recurring bill has already ended.")
    rb.status = "ended"
    rb.end_date = end_date or date.today()
    rb.next_bill_date = None
    rb.version += 1
    await session.commit()
    await session.refresh(rb)
    return await _to_detail(session, rb)


async def _execute_claim(
    session: AsyncSession,
    rb: RecurringBill,
    user_id: uuid.UUID,
    period_start: date,
    period_end: date,
    *,
    advance_next: bool,
) -> tuple[RecurringBillRunOut, str]:
    """Claim `period_start`, create draft bill (`submit=False`), and link it."""
    existing = await session.scalar(
        select(RecurringBillRun).where(
            RecurringBillRun.recurring_bill_id == rb.id,
            RecurringBillRun.period_start == period_start,
        )
    )
    if existing is not None:
        if existing.status != "failed":
            return RecurringBillRunOut.model_validate(existing), "skipped"
        await session.execute(delete(RecurringBillRun).where(RecurringBillRun.id == existing.id))
        await session.flush()

    run_id = uuid.uuid4()
    run = RecurringBillRun(
        id=run_id,
        recurring_bill_id=rb.id,
        period_start=period_start,
        period_end=period_end,
        status="created",
    )
    session.add(run)
    # Read now: a rollback expires `rb`, and async code cannot reload it.
    rb_id, rb_updated_at = rb.id, rb.updated_at
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        winner = await session.scalar(
            select(RecurringBillRun).where(
                RecurringBillRun.recurring_bill_id == rb_id,
                RecurringBillRun.period_start == period_start,
            )
        )
        return (RecurringBillRunOut.model_validate(winner), "skipped") if winner else (RecurringBillRunOut(
            id=run_id, period_start=period_start, period_end=period_end, status="skipped", created_at=rb_updated_at
        ), "skipped")

    lines = list(
        (await session.execute(
            select(RecurringBillLine)
            .where(RecurringBillLine.recurring_bill_id == rb.id)
            .order_by(RecurringBillLine.line_no)
        )).scalars().all()
    )
    bill_lines = [
        BillLineInput(
            line_kind="expense",
            ledger_account_id=l.ledger_account_id,
            expense_category_id=l.expense_category_id,
            description=l.description,
            hsn_sac=l.hsn_sac,
            quantity=to_decimal(l.quantity),
            unit_price=to_decimal(l.unit_price),
            tax_category_code=l.tax_category_code,
            itc_claimable=l.itc_claimable,
            subscription_id=l.subscription_id,
            work_unit_id=l.work_unit_id,
            org_unit_id=l.org_unit_id,
        )
        for l in lines
    ]
    payload = BillCreate(
        vendor_id=rb.vendor_id,
        vendor_invoice_no=None,
        bill_date=period_start,
        due_date=period_start + timedelta(days=rb.due_days or 0),
        currency=rb.currency,
        notes=f"Auto-drafted from recurring bill '{rb.name}'",
        submit=False,
        lines=bill_lines,
    )
    try:
        bill = await bill_service.create_bill(session, rb.organization_id, user_id, payload)
        # Re-load after create_bill's commit.
        run_row = await session.get(RecurringBillRun, run_id)
        rb_row = await session.get(RecurringBill, rb.id)
        if run_row is not None:
            run_row.bill_id = bill.id
            run_row.status = "created"
            run_row.error = None
        if advance_next and rb_row is not None:
            next_start = period_end + timedelta(days=1)
            if rb_row.end_date is not None and next_start > rb_row.end_date:
                rb_row.next_bill_date = None
                rb_row.status = "ended"
            else:
                rb_row.next_bill_date = next_start
            rb_row.version += 1
        await session.commit()
        return RecurringBillRunOut.model_validate(run_row), "created"
    except Exception as exc:
        await session.rollback()
        run_row = await session.get(RecurringBillRun, run_id)
        if run_row is not None:
            run_row.status = "failed"
            run_row.error = str(exc)[:1000]
            await session.commit()
            return RecurringBillRunOut.model_validate(run_row), "failed"
        raise


async def run_now(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    rb_id: uuid.UUID,
    period_start: Optional[date] = None,
) -> RecurringBillRunOut:
    rb = await _load(session, org_id, rb_id)
    if rb.status == "ended":
        raise RecurringBillStateError("INVALID_STATE", "Ended recurring bills cannot be run.")
    start = period_start or rb.next_bill_date or rb.start_date
    anchor_day = rb.start_date.day
    p_start, p_end = period_bounds(start, rb.period, anchor_day=anchor_day)
    if rb.end_date is not None and p_end > rb.end_date:
        p_end = rb.end_date
    run_out, outcome = await _execute_claim(session, rb, user_id, p_start, p_end, advance_next=(start == rb.next_bill_date))
    if outcome == "skipped":
        raise RecurringBillStateError("PERIOD_ALREADY_RUN", f"A bill has already been created for period starting {p_start.isoformat()}.")
    return run_out


async def run_one_recurring_bill(
    session_factory: async_sessionmaker[AsyncSession],
    rb_id: uuid.UUID,
    today: date,
) -> str:
    try:
        async with session_factory() as session:
            rb = await session.get(RecurringBill, rb_id)
            if (
                rb is None
                or rb.status != "active"
                or rb.next_bill_date is None
                or rb.next_bill_date > today
                or not is_recurring_period(rb.period)
            ):
                return "skipped"
            if rb.end_date is not None and rb.next_bill_date > rb.end_date:
                rb.status = "ended"
                rb.next_bill_date = None
                await session.commit()
                return "ended"
            p_start, p_end = period_bounds(rb.next_bill_date, rb.period, anchor_day=rb.start_date.day)
            if rb.end_date is not None and p_end > rb.end_date:
                p_end = rb.end_date
            _run_out, outcome = await _execute_claim(session, rb, SYSTEM_USER_ID, p_start, p_end, advance_next=True)
            return outcome
    except SQLAlchemyError as exc:
        logger.warning("Recurring bill %s error: %s", rb_id, exc)
        return "failed"


async def run_recurring_bills(
    session_factory: async_sessionmaker[AsyncSession],
    today: Optional[date] = None,
) -> dict[str, int]:
    run_date = today or date.today()
    async with session_factory() as session:
        due_ids = list(
            (await session.execute(
                select(RecurringBill.id)
                .where(
                    RecurringBill.status == "active",
                    RecurringBill.next_bill_date.is_not(None),
                    RecurringBill.next_bill_date <= run_date,
                )
                .order_by(RecurringBill.organization_id, RecurringBill.next_bill_date, RecurringBill.id)
            )).scalars().all()
        )
    counts = {"created": 0, "ended": 0, "skipped": 0, "failed": 0}
    for rb_id in due_ids:
        outcome = await run_one_recurring_bill(session_factory, rb_id, run_date)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts
