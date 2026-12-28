"""Leave plans, double-entry accrual ledger, and leave request management."""

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import case, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession


from exceptions import ApprovalsUnavailableError, ConflictError, ValidationFailedError, WorkerNotFoundError
from models.absence import LeaveAccrualLedger, LeavePlan, LeaveRequest
from models.worker import Worker
from services import leave_approvals
from services.attendance_service import get_default_shift, recompute_app_attendance_lateness
from services.leave_approvals import LeaveApprovals
from services.leave_rules import is_half_day_request
from services.local_time import local_wall_time, zone_named
from schemas.absence import (
    BalanceAdjustmentRequest,
    LeaveBalanceSummary,
    LeavePlanCreate,
    LeavePlanUpdate,
    LeaveRequestCreate,
)


def _validate_plan_combination(is_unlimited: bool, is_encashable: bool) -> None:
    if is_unlimited and is_encashable:
        raise ValidationFailedError("is_encashable", "An unlimited leave plan cannot be encashable")


def half_day_window(shift, day_part: str) -> tuple[Optional[time], Optional[time]]:
    """Split the default shift at its midpoint; return (None, None) when missing or overnight."""
    if shift is None or shift.end_time <= shift.start_time:
        return None, None
    start_dt = datetime.combine(date.min, shift.start_time)
    end_dt = datetime.combine(date.min, shift.end_time)
    mid_dt = start_dt + (end_dt - start_dt) / 2
    mid_time = mid_dt.time().replace(microsecond=0)
    if day_part == "first_half":
        return shift.start_time, mid_time
    if day_part == "second_half":
        return mid_time, shift.end_time
    return None, None


def short_leave_limit_minutes(shift) -> Decimal:
    """Half the default shift length in minutes, or 240 minutes when there is no shift."""
    if shift is None or shift.end_time == shift.start_time:
        return Decimal("240")
    start_dt = datetime.combine(date.min, shift.start_time)
    end_dt = datetime.combine(date.min, shift.end_time)
    if shift.end_time < shift.start_time:
        end_dt += timedelta(days=1)
    return Decimal(str((end_dt - start_dt).total_seconds())) / Decimal("120")


def requests_clash(
    existing: LeaveRequest,
    day_part: str,
    start_time: Optional[time],
    end_time: Optional[time],
) -> bool:
    """Whether two date-overlapping leave requests conflict."""
    existing_part = existing.day_part or "full_day"
    if existing_part == "full_day" or day_part == "full_day":
        return True
    if existing_part == day_part and existing_part in ("first_half", "second_half"):
        return True
    if {existing_part, day_part} == {"first_half", "second_half"}:
        return False
    if (
        existing.start_time is None
        or existing.end_time is None
        or start_time is None
        or end_time is None
    ):
        return True
    return existing.start_time < end_time and start_time < existing.end_time


async def create_leave_plan(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: LeavePlanCreate,
) -> LeavePlan:
    _validate_plan_combination(data.is_unlimited, data.is_encashable)

    existing = await session.execute(
        select(LeavePlan).where(
            LeavePlan.organization_id == organization_id,
            LeavePlan.code == data.code,
        )
    )
    if existing.scalar_one_or_none():
        raise ConflictError(f"Leave plan '{data.code}' already exists")

    plan = LeavePlan(
        organization_id=organization_id,
        code=data.code,
        name=data.name,
        annual_quota=data.annual_quota,
        accrual_frequency=data.accrual_frequency,
        carryforward_max=data.carryforward_max,
        is_encashable=data.is_encashable,
        is_unlimited=data.is_unlimited,
        is_paid=data.is_paid,
    )
    session.add(plan)
    await session.flush()
    await session.refresh(plan)
    return plan


async def update_leave_plan(
    session: AsyncSession,
    organization_id: uuid.UUID,
    leave_plan_id: uuid.UUID,
    data: LeavePlanUpdate,
) -> LeavePlan:
    plan = await require_leave_plan(session, organization_id, leave_plan_id)
    updates = data.model_dump(exclude_unset=True)
    merged_unlimited = updates.get("is_unlimited", plan.is_unlimited)
    merged_encashable = updates.get("is_encashable", plan.is_encashable)
    _validate_plan_combination(bool(merged_unlimited), bool(merged_encashable))
    for field_name, value in updates.items():
        setattr(plan, field_name, value)
    await session.flush()
    await session.refresh(plan)
    return plan


async def list_leave_plans(
    session: AsyncSession,
    organization_id: uuid.UUID,
) -> List[LeavePlan]:
    result = await session.execute(
        select(LeavePlan)
        .where(LeavePlan.organization_id == organization_id)
        .order_by(LeavePlan.code.asc())
    )
    return list(result.scalars().all())


async def get_leave_balance(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    leave_plan_id: uuid.UUID,
) -> Decimal:
    """
    Returns current active balance for worker in given leave plan.
    Computed directly as sum of units_days across the immutable ledger.
    """
    result = await session.execute(
        select(func.coalesce(func.sum(LeaveAccrualLedger.units_days), 0.0)).where(
            LeaveAccrualLedger.organization_id == organization_id,
            LeaveAccrualLedger.worker_id == worker_id,
            LeaveAccrualLedger.leave_plan_id == leave_plan_id,
        )
    )
    val = result.scalar_one()
    return Decimal(str(val))



async def post_ledger_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    leave_plan_id: uuid.UUID,
    transaction_type: str,
    units_days: Decimal,
    effective_date: date,
    reference_id: Optional[str] = None,
    description: Optional[str] = None,
) -> LeaveAccrualLedger:
    """
    Double-entry immutable balance transaction.
    `effective_date` supports historical entries for imported workforce.
    """
    if units_days == 0:
        raise ValidationFailedError("units_days", "Ledger transaction units cannot be zero")

    current_balance = await get_leave_balance(session, organization_id, worker_id, leave_plan_id)
    new_balance = current_balance + units_days

    entry = LeaveAccrualLedger(
        organization_id=organization_id,
        worker_id=worker_id,
        leave_plan_id=leave_plan_id,
        transaction_type=transaction_type,
        units_days=units_days,
        balance_after=new_balance,
        reference_id=reference_id,
        effective_date=effective_date,
        description=description,
    )
    session.add(entry)
    await session.flush()
    await session.refresh(entry)
    return entry


async def get_worker_balances(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    today: Optional[date] = None,
) -> List[LeaveBalanceSummary]:
    worker = await session.get(Worker, worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    plans = await list_leave_plans(session, organization_id)
    year = (today or date.today()).year
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)

    bal_rows = (
        await session.execute(
            select(
                LeaveAccrualLedger.leave_plan_id,
                func.coalesce(func.sum(LeaveAccrualLedger.units_days), 0),
            )
            .where(
                LeaveAccrualLedger.organization_id == organization_id,
                LeaveAccrualLedger.worker_id == worker_id,
            )
            .group_by(LeaveAccrualLedger.leave_plan_id)
        )
    ).all()
    balances = {plan_id: Decimal(str(total)) for plan_id, total in bal_rows}

    usage_rows = (
        await session.execute(
            select(
                LeaveRequest.leave_plan_id,
                func.coalesce(func.sum(LeaveRequest.days_count), 0),
                func.coalesce(
                    func.sum(
                        case(
                            (LeaveRequest.day_part == "short_leave", func.coalesce(LeaveRequest.minutes, 0)),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .where(
                LeaveRequest.organization_id == organization_id,
                LeaveRequest.worker_id == worker_id,
                LeaveRequest.status == "approved",
                LeaveRequest.start_date >= year_start,
                LeaveRequest.start_date <= year_end,
            )
            .group_by(LeaveRequest.leave_plan_id)
        )
    ).all()
    usage = {
        plan_id: (Decimal(str(taken)), int(short_mins or 0))
        for plan_id, taken, short_mins in usage_rows
    }

    summaries = []
    for plan in plans:
        taken_this_year, short_mins_this_year = usage.get(plan.id, (Decimal("0"), 0))
        summaries.append(
            LeaveBalanceSummary(
                leave_plan_id=plan.id,
                plan_code=plan.code,
                plan_name=plan.name,
                current_balance=Decimal("0") if plan.is_unlimited else balances.get(plan.id, Decimal("0")),
                is_encashable=plan.is_encashable,
                is_unlimited=bool(plan.is_unlimited),
                taken_this_year=taken_this_year,
                short_leave_minutes_this_year=short_mins_this_year,
            )
        )
    return summaries


async def submit_leave_request(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: LeaveRequestCreate,
    approvals: Optional[LeaveApprovals] = None,
) -> LeaveRequest:
    """Checked here (dates, balance), then raised in control for its approvers; 503 and nothing saved when control is down."""
    worker = await session.get(Worker, data.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    plan = await session.get(LeavePlan, data.leave_plan_id)
    if not plan or plan.organization_id != organization_id:
        raise WorkerNotFoundError("Leave plan not found")

    day_part = data.day_part
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    minutes: Optional[int] = None

    if day_part == "full_day":
        days_count = data.days_count
    elif day_part in ("first_half", "second_half"):
        shift = await get_default_shift(session, organization_id)
        start_time, end_time = half_day_window(shift, day_part)
        days_count = Decimal("0.5")
    else:
        if not plan.is_unlimited:
            raise ValidationFailedError("leave_plan_id", "Short leave is only available on an unlimited leave plan")
        shift = await get_default_shift(session, organization_id)
        assert data.start_time is not None and data.end_time is not None
        duration = datetime.combine(date.min, data.end_time) - datetime.combine(date.min, data.start_time)
        duration_minutes = Decimal(str(duration.total_seconds())) / Decimal("60")
        if duration_minutes >= short_leave_limit_minutes(shift):
            raise ValidationFailedError(
                "end_time",
                "Short leave must be shorter than a half day; please apply for a half day instead.",
            )
        start_time = data.start_time
        end_time = data.end_time
        minutes = int(duration.total_seconds() // 60)
        days_count = Decimal("0")

    # The same days cannot be asked for twice (part-day requests clash only when halves/windows collide).
    overlapping_rows = (
        await session.execute(
            select(LeaveRequest).where(
                LeaveRequest.organization_id == organization_id,
                LeaveRequest.worker_id == data.worker_id,
                LeaveRequest.status.in_(("pending", "approved")),
                LeaveRequest.start_date <= data.end_date,
                LeaveRequest.end_date >= data.start_date,
            )
        )
    ).scalars().all()
    if any(requests_clash(existing, day_part, start_time, end_time) for existing in overlapping_rows):
        raise ConflictError("These dates overlap a leave request already pending or approved", code="LEAVE_OVERLAP")

    # Check sufficient balance for limited plans, counting what is already asked for and still waiting.
    if not plan.is_unlimited:
        current_balance = await get_leave_balance(session, organization_id, data.worker_id, data.leave_plan_id)
        pending_days = (
            await session.execute(
                select(func.coalesce(func.sum(LeaveRequest.days_count), 0)).where(
                    LeaveRequest.organization_id == organization_id,
                    LeaveRequest.worker_id == data.worker_id,
                    LeaveRequest.leave_plan_id == data.leave_plan_id,
                    LeaveRequest.status == "pending",
                )
            )
        ).scalar_one()
        current_balance -= Decimal(str(pending_days))
        if current_balance < days_count:
            raise ValidationFailedError(
                "days_count",
                f"Insufficient leave balance: requested {days_count} days, available {current_balance} days",
            )

    leave_req = LeaveRequest(
        id=uuid.uuid4(),
        organization_id=organization_id,
        worker_id=data.worker_id,
        leave_plan_id=data.leave_plan_id,
        start_date=data.start_date,
        end_date=data.end_date,
        days_count=days_count,
        day_part=day_part,
        start_time=start_time,
        end_time=end_time,
        minutes=minutes,
        reason=data.reason,
        status="pending",
    )
    requester = approvals.actor.user_id if approvals is not None else None
    leave_req.approval_request_id = await leave_approvals.raise_request(session, approvals, leave_req, worker, requester)
    session.add(leave_req)
    await session.flush()
    await session.refresh(leave_req)
    return leave_req


async def require_leave_plan(session: AsyncSession, organization_id: uuid.UUID, leave_plan_id: uuid.UUID) -> LeavePlan:
    plan = await session.get(LeavePlan, leave_plan_id)
    if not plan or plan.organization_id != organization_id:
        raise WorkerNotFoundError("Leave plan not found")
    return plan


async def get_leave_request(
    session: AsyncSession, organization_id: uuid.UUID, request_id: uuid.UUID, lock: bool = False
) -> LeaveRequest:
    """The request; `lock` holds its row so two approvers cannot both debit the balance."""
    stmt = select(LeaveRequest).where(LeaveRequest.id == request_id, LeaveRequest.organization_id == organization_id)
    if lock:
        stmt = stmt.with_for_update()
    leave_req = (await session.execute(stmt)).scalar_one_or_none()
    if not leave_req:
        raise WorkerNotFoundError("Leave request not found")
    return leave_req


async def list_leave_requests(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    worker_ids=None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> tuple[list[tuple[LeaveRequest, str]], int]:
    """
    (request, employee name) newest first, and how many match in all. `worker_ids` (a subquery)
    narrows the list to the employees the caller reaches; `limit`/`offset` page it.
    """
    conditions = [LeaveRequest.organization_id == organization_id]
    if worker_ids is not None:
        conditions.append(LeaveRequest.worker_id.in_(worker_ids))
    if worker_id:
        conditions.append(LeaveRequest.worker_id == worker_id)
    if status:
        conditions.append(LeaveRequest.status == status)
    total = (await session.execute(select(func.count()).select_from(LeaveRequest).where(*conditions))).scalar_one()
    query = (
        select(LeaveRequest, Worker.first_name, Worker.last_name)
        .join(Worker, Worker.id == LeaveRequest.worker_id)
        .where(*conditions)
        .order_by(desc(LeaveRequest.created_at), desc(LeaveRequest.id))
        .offset(offset)
    )
    if limit is not None:
        query = query.limit(limit)
    rows = (await session.execute(query)).all()
    return [(row[0], f"{row[1] or ''} {row[2] or ''}".strip()) for row in rows], total


async def approve_leave_request(
    session: AsyncSession,
    organization_id: uuid.UUID,
    request_id: uuid.UUID,
    approver_id: uuid.UUID,
    approved: bool,
    approvals: Optional[LeaveApprovals] = None,
    zone: Optional[ZoneInfo] = None,
) -> LeaveRequest:
    """
    Control decides whether the caller may decide it (gap plan C4.3); the request is approved (and the
    days debited for limited plans) or rejected once control's request is finished. One step of several: still pending.
    """
    leave_req = await get_leave_request(session, organization_id, request_id, lock=True)

    if leave_req.status != "pending":
        raise ConflictError(f"Leave request is already {leave_req.status}")
    worker = await session.get(Worker, leave_req.worker_id)
    plan = await session.get(LeavePlan, leave_req.leave_plan_id)
    is_unlimited = bool(plan and plan.is_unlimited)

    if approved and not is_unlimited:
        current_balance = await get_leave_balance(
            session, organization_id, leave_req.worker_id, leave_req.leave_plan_id
        )
        if current_balance < leave_req.days_count:
            raise ValidationFailedError(
                "days_count",
                f"Insufficient leave balance: requested {leave_req.days_count} days, available {current_balance} days",
            )
    outcome = await leave_approvals.decide(session, approvals, leave_req, worker, "approve" if approved else "reject")
    if not outcome.request_completed:
        await session.flush()
        await session.refresh(leave_req)
        return leave_req

    if approved:
        leave_req.status = "approved"
        leave_req.approved_by = approver_id
        # Post double-entry deduction to ledger only for limited plans with positive days.
        if not is_unlimited and leave_req.days_count > 0:
            await post_ledger_transaction(
                session=session,
                organization_id=organization_id,
                worker_id=leave_req.worker_id,
                leave_plan_id=leave_req.leave_plan_id,
                transaction_type="debit_leave",
                units_days=-leave_req.days_count,
                effective_date=leave_req.start_date,
                reference_id=str(leave_req.id),
                description=f"Approved leave from {leave_req.start_date} to {leave_req.end_date}",
            )
        await session.flush()
        await recompute_app_attendance_lateness(
            session,
            organization_id,
            leave_req.worker_id,
            leave_req.start_date,
            leave_req.end_date,
            zone or zone_named(None),
        )
    else:
        leave_req.status = "rejected"
        leave_req.approved_by = approver_id

    await session.flush()
    await session.refresh(leave_req)
    return leave_req


async def cancel_leave_request(
    session: AsyncSession,
    organization_id: uuid.UUID,
    request_id: uuid.UUID,
    approvals: Optional[LeaveApprovals] = None,
    zone: Optional[ZoneInfo] = None,
) -> LeaveRequest:
    """
    Cancel a pending request (withdrawing its control request) or an approved request that has not
    started yet in organization local time (reversing whatever was debited under this request).
    """
    leave_req = await get_leave_request(session, organization_id, request_id, lock=True)

    if leave_req.status in ("rejected", "cancelled"):
        raise ConflictError(f"Leave request is already {leave_req.status}")

    if leave_req.status == "pending":
        if leave_req.approval_request_id is not None:
            if approvals is None:
                raise ApprovalsUnavailableError()
            await approvals.control.withdraw(
                organization_id,
                leave_req.approval_request_id,
                "Leave request cancelled",
            )
        leave_req.status = "cancelled"
    else:
        now_local = local_wall_time(datetime.now(timezone.utc), zone or zone_named(None))
        today_local = now_local.date()
        before_start = leave_req.start_date > today_local or (
            leave_req.start_date == today_local
            and leave_req.start_time is not None
            and leave_req.start_time > now_local.time()
        )
        if not before_start:
            raise ConflictError("This leave has already started and cannot be cancelled", code="LEAVE_STARTED")

        debited_total = (
            await session.execute(
                select(func.coalesce(func.sum(LeaveAccrualLedger.units_days), 0)).where(
                    LeaveAccrualLedger.organization_id == organization_id,
                    LeaveAccrualLedger.worker_id == leave_req.worker_id,
                    LeaveAccrualLedger.leave_plan_id == leave_req.leave_plan_id,
                    LeaveAccrualLedger.reference_id == str(leave_req.id),
                    LeaveAccrualLedger.transaction_type == "debit_leave",
                )
            )
        ).scalar_one()
        reversal_units = -Decimal(str(debited_total))
        if reversal_units > 0:
            await post_ledger_transaction(
                session=session,
                organization_id=organization_id,
                worker_id=leave_req.worker_id,
                leave_plan_id=leave_req.leave_plan_id,
                transaction_type="reversal",
                units_days=reversal_units,
                effective_date=leave_req.start_date,
                reference_id=str(leave_req.id),
                description=f"Cancelled approved leave from {leave_req.start_date} to {leave_req.end_date}",
            )
        leave_req.status = "cancelled"

    await session.flush()
    await session.refresh(leave_req)
    return leave_req
