"""Leave plans, double-entry accrual ledger, and leave request management."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession


from exceptions import ConflictError, ValidationFailedError, WorkerNotFoundError
from models.absence import LeaveAccrualLedger, LeavePlan, LeaveRequest
from models.worker import Worker
from services import leave_approvals
from services.leave_approvals import LeaveApprovals
from schemas.absence import (
    BalanceAdjustmentRequest,
    LeaveBalanceSummary,
    LeavePlanCreate,
    LeavePlanUpdate,
    LeaveRequestCreate,
)


async def create_leave_plan(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: LeavePlanCreate,
) -> LeavePlan:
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
    for field_name, value in data.model_dump(exclude_unset=True).items():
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
) -> List[LeaveBalanceSummary]:
    worker = await session.get(Worker, worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    plans = await list_leave_plans(session, organization_id)
    summaries = []
    for plan in plans:
        bal = await get_leave_balance(session, organization_id, worker_id, plan.id)
        summaries.append(
            LeaveBalanceSummary(
                leave_plan_id=plan.id,
                plan_code=plan.code,
                plan_name=plan.name,
                current_balance=bal,
                is_encashable=plan.is_encashable,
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

    # The same days cannot be asked for twice
    overlapping = await session.execute(
        select(LeaveRequest.id).where(
            LeaveRequest.organization_id == organization_id,
            LeaveRequest.worker_id == data.worker_id,
            LeaveRequest.status.in_(("pending", "approved")),
            LeaveRequest.start_date <= data.end_date,
            LeaveRequest.end_date >= data.start_date,
        )
    )
    if overlapping.first():
        raise ConflictError("These dates overlap a leave request already pending or approved", code="LEAVE_OVERLAP")

    # Check sufficient balance, counting what is already asked for and still waiting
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
    if current_balance < data.days_count:
        raise ValidationFailedError(
            "days_count",
            f"Insufficient leave balance: requested {data.days_count} days, available {current_balance} days",
        )

    leave_req = LeaveRequest(
        id=uuid.uuid4(),
        organization_id=organization_id,
        worker_id=data.worker_id,
        leave_plan_id=data.leave_plan_id,
        start_date=data.start_date,
        end_date=data.end_date,
        days_count=data.days_count,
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
) -> LeaveRequest:
    """
    Control decides whether the caller may decide it (gap plan C4.3); the request is approved (and the
    days debited) or rejected once control's request is finished. One step of several: still pending.
    """
    leave_req = await get_leave_request(session, organization_id, request_id, lock=True)

    if leave_req.status != "pending":
        raise ConflictError(f"Leave request is already {leave_req.status}")
    worker = await session.get(Worker, leave_req.worker_id)

    if approved:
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
        # Post double-entry deduction to ledger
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
    else:
        leave_req.status = "rejected"
        leave_req.approved_by = approver_id

    await session.flush()
    await session.refresh(leave_req)
    return leave_req
