"""Offboarding, Clearance Matrix, and Full-and-Final (F&F) Settlement service layer."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import settings
from exceptions import ConflictError, ValidationFailedError, WorkerNotFoundError
from models.absence import LeaveAccrualLedger, LeavePlan
from models.job_architecture import Position
from models.platform import Outbox
from models.separation import (
    ExitClearance,
    FullAndFinalSettlement,
    SeparationCase,
)
from models.worker import PositionAssignment, Worker, WorkerTimelineEvent
from models.worker_post import WorkerPost
from schemas.separation import SeparationInitiateRequest, SeparationUpdateRequest, UpdateClearanceRequest
from services.codes import next_separation_code
from services.leave_service import get_leave_balance, post_ledger_transaction
from services.payroll_service import get_worker_salary_structure
from services.identity_sync import queue_sync
from services.posts import ENDED, end_all_posts, refresh_seat

CLEARANCE_DEPARTMENTS = ["it_assets", "finance", "admin", "team_lead", "hr"]
CLEARANCE_STATUSES = ("pending", "cleared", "blocked")
# A case still open; an exited or withdrawn one is closed.
CLOSED_STATUSES = ("exited", "withdrawn")
# Once the settlement is worked out, the clearances it relied on are fixed.
SETTLED_STATUSES = ("settled", "exited", "withdrawn")


async def initiate_separation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: SeparationInitiateRequest,
) -> SeparationCase:
    worker = await session.get(Worker, data.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    if worker.status == "exited":
        raise ConflictError("Worker has already exited")

    open_case = await session.execute(
        select(SeparationCase.id).where(
            SeparationCase.organization_id == organization_id,
            SeparationCase.worker_id == data.worker_id,
            SeparationCase.status.not_in(CLOSED_STATUSES),
        )
    )
    if open_case.first():
        raise ConflictError("Worker already has an open separation case")

    sep_code = await next_separation_code(session, organization_id)
    sep = SeparationCase(
        organization_id=organization_id,
        separation_code=sep_code,
        worker_id=data.worker_id,
        separation_type=data.separation_type,
        resignation_date=data.resignation_date,
        contractual_lwd=data.contractual_lwd,
        agreed_lwd=data.agreed_lwd,
        notice_shortfall_days=data.notice_shortfall_days,
        reason=data.reason,
        status="clearance_pending",
    )
    session.add(sep)
    await session.flush()

    # Create 5 department clearance checklist rows
    for dept in CLEARANCE_DEPARTMENTS:
        clearance = ExitClearance(
            organization_id=organization_id,
            separation_id=sep.id,
            department=dept,
            status="pending",
        )
        session.add(clearance)

    # Update worker status and dates
    worker.status = "noticed"
    worker.resignation_date = data.resignation_date
    worker.last_working_date = data.agreed_lwd

    # Add milestone to timeline
    timeline = WorkerTimelineEvent(
        organization_id=organization_id,
        worker_id=worker.id,
        event_category="resignation",
        title=f"Separation Initiated: {data.separation_type}",
        description=f"Resignation submitted on {data.resignation_date}. Agreed LWD: {data.agreed_lwd}",
        effective_date=data.resignation_date,
        new_state={"separation_code": sep_code, "status": "noticed"},
    )
    session.add(timeline)

    await session.flush()
    return await get_separation_case(session, organization_id, sep.id)


async def withdraw_separation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
    reason: Optional[str] = None,
) -> SeparationCase:
    """A resignation taken back before settlement: the employee stays, as they were before it."""
    sep = await get_separation_case(session, organization_id, separation_id)
    if sep.status in SETTLED_STATUSES:
        raise ConflictError(f"This exit is {sep.status} and can no longer be withdrawn", code="SEPARATION_STATE")
    worker = await session.get(Worker, sep.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    sep.status = "withdrawn"
    worker.status = "active"
    worker.resignation_date = None
    worker.last_working_date = None  # the login no longer ends
    await queue_sync(session, worker)
    session.add(
        WorkerTimelineEvent(
            organization_id=organization_id,
            worker_id=worker.id,
            event_category="resignation_withdrawn",
            title="Separation withdrawn",
            description=reason,
            effective_date=date.today(),
            new_state={"separation_code": sep.separation_code, "status": "active"},
        )
    )
    await session.flush()
    return await get_separation_case(session, organization_id, separation_id)


async def update_separation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
    data: SeparationUpdateRequest,
) -> SeparationCase:
    """
    Correct an exit's details, even after it is finalized (someone left earlier than planned). A new last
    working day follows into everything that copied it: the employee, their login, the posts the exit ended,
    the leave it paid out and the exit on their timeline. The settlement's figures are worked out again.
    """
    sep = await get_separation_case(session, organization_id, separation_id)
    if sep.status == "withdrawn":
        raise ConflictError("This exit was withdrawn and can no longer be changed", code="SEPARATION_STATE")
    worker = await session.get(Worker, sep.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    changes = data.model_dump(exclude_unset=True)
    resignation_date = changes.get("resignation_date") or sep.resignation_date
    if (changes.get("contractual_lwd") or sep.contractual_lwd) < resignation_date:
        raise ValidationFailedError("contractual_lwd", "Cannot be earlier than the resignation date")
    if (changes.get("agreed_lwd") or sep.agreed_lwd) < resignation_date:
        raise ValidationFailedError("agreed_lwd", "Cannot be earlier than the resignation date")

    old_lwd = sep.agreed_lwd
    before = {field: str(getattr(sep, field)) for field in changes}
    for field, value in changes.items():
        if value is not None or field == "reason":
            setattr(sep, field, value)

    worker.resignation_date = sep.resignation_date
    worker.last_working_date = sep.agreed_lwd
    if sep.agreed_lwd != old_lwd and sep.status == "exited":
        await _move_exit_date(session, sep, old_lwd)
    if sep.settlement is not None:
        await _refigure_settlement(session, sep)
    await queue_sync(session, worker)  # the login ends on the new last working day

    session.add(
        WorkerTimelineEvent(
            organization_id=organization_id,
            worker_id=worker.id,
            event_category="separation_updated",
            title="Exit details changed",
            description=f"Last working day {sep.agreed_lwd}" + (f" (was {old_lwd})" if sep.agreed_lwd != old_lwd else ""),
            effective_date=date.today(),
            previous_state=before,
            new_state={field: str(getattr(sep, field)) for field in changes},
        )
    )
    await session.flush()
    return await get_separation_case(session, organization_id, separation_id)


async def _move_exit_date(session: AsyncSession, sep: SeparationCase, old_lwd: date) -> None:
    """A finalized exit wrote its last working day into posts, the leave ledger and the timeline: move them."""
    posts = await session.execute(
        select(WorkerPost).where(
            WorkerPost.organization_id == sep.organization_id,
            WorkerPost.worker_id == sep.worker_id,
            WorkerPost.status == ENDED,
            WorkerPost.end_date == old_lwd,
        )
    )
    for post in posts.scalars().all():
        post.end_date = max(sep.agreed_lwd, post.start_date)

    encashments = await session.execute(
        select(LeaveAccrualLedger).where(
            LeaveAccrualLedger.organization_id == sep.organization_id,
            LeaveAccrualLedger.worker_id == sep.worker_id,
            LeaveAccrualLedger.transaction_type == "encashment",
            LeaveAccrualLedger.reference_id == str(sep.id),
        )
    )
    for entry in encashments.scalars().all():
        entry.effective_date = sep.agreed_lwd

    exits = await session.execute(
        select(WorkerTimelineEvent).where(
            WorkerTimelineEvent.organization_id == sep.organization_id,
            WorkerTimelineEvent.worker_id == sep.worker_id,
            WorkerTimelineEvent.event_category == "exit",
            WorkerTimelineEvent.effective_date == old_lwd,
        )
    )
    for event in exits.scalars().all():
        event.effective_date = sep.agreed_lwd
        event.description = f"Relieved from duty on {sep.agreed_lwd}. F&F settlement finalized."


async def _refigure_settlement(session: AsyncSession, sep: SeparationCase) -> None:
    """
    The notice shortfall may have changed: work its deduction and the net payable out again. The leave
    paid out stays as settled (after an exit it has already left the balance).
    """
    settlement = sep.settlement
    struct = await get_worker_salary_structure(session, sep.organization_id, sep.worker_id)
    daily_basic = (struct.basic_salary / Decimal("30.0")) if struct else Decimal("0.0")
    settlement.notice_shortfall_deduction = (Decimal(str(sep.notice_shortfall_days)) * daily_basic).quantize(Decimal("0.01"))
    settlement.net_payable = max(
        settlement.unpaid_worked_days_amount + settlement.encashable_leaves_amount - settlement.notice_shortfall_deduction,
        Decimal("0.0"),
    ).quantize(Decimal("0.01"))
    settlement.currency = struct.currency if struct else settings.default_currency


async def _debit_encashed_leave(session: AsyncSession, sep: SeparationCase) -> None:
    """The leave paid out in the settlement leaves the balance, so it is never paid twice."""
    plans = await session.execute(
        select(LeavePlan).where(LeavePlan.organization_id == sep.organization_id, LeavePlan.is_encashable == True)
    )
    for plan in plans.scalars().all():
        balance = await get_leave_balance(session, sep.organization_id, sep.worker_id, plan.id)
        if balance > Decimal("0.0"):
            await post_ledger_transaction(
                session, sep.organization_id, sep.worker_id, plan.id, transaction_type="encashment",
                units_days=-balance, effective_date=sep.agreed_lwd, reference_id=str(sep.id),
                description=f"Encashed in the full-and-final settlement of {sep.separation_code}",
            )


async def get_separation_case(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
) -> SeparationCase:
    result = await session.execute(
        select(SeparationCase)
        .options(
            selectinload(SeparationCase.clearances),
            selectinload(SeparationCase.settlement),
        )
        .where(
            SeparationCase.id == separation_id,
            SeparationCase.organization_id == organization_id,
        )
    )
    sep = result.scalar_one_or_none()
    if not sep:
        raise WorkerNotFoundError("Separation case not found")
    return sep


async def list_separations(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    worker_ids=None,
) -> List[SeparationCase]:
    """`worker_ids` (a subquery) narrows the list to the employees the caller reaches."""
    query = (
        select(SeparationCase)
        .options(
            selectinload(SeparationCase.clearances),
            selectinload(SeparationCase.settlement),
        )
        .where(SeparationCase.organization_id == organization_id)
    )
    if worker_ids is not None:
        query = query.where(SeparationCase.worker_id.in_(worker_ids))
    if worker_id:
        query = query.where(SeparationCase.worker_id == worker_id)
    if status:
        query = query.where(SeparationCase.status == status)
    query = query.order_by(desc(SeparationCase.created_at))
    result = await session.execute(query)
    return list(result.scalars().all())


async def update_department_clearance(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
    approver_id: uuid.UUID,
    data: UpdateClearanceRequest,
) -> SeparationCase:
    sep = await get_separation_case(session, organization_id, separation_id)
    if sep.status in SETTLED_STATUSES:
        raise ConflictError(f"This exit is {sep.status}; its clearances can no longer change", code="SEPARATION_STATE")
    if data.status not in CLEARANCE_STATUSES:
        raise ValidationFailedError("status", f"Must be one of: {', '.join(CLEARANCE_STATUSES)}")

    target_clearance = None
    for cl in sep.clearances:
        if cl.department == data.department:
            target_clearance = cl
            break

    if not target_clearance:
        raise ValidationFailedError("department", f"Invalid clearance department: {data.department}")

    target_clearance.status = data.status
    target_clearance.cleared_by = approver_id
    if data.remarks:
        target_clearance.remarks = data.remarks

    # All cleared completes the clearance; a clearance taken back reopens it.
    all_cleared = all(cl.status == "cleared" for cl in sep.clearances)
    sep.status = "clearance_completed" if all_cleared else "clearance_pending"

    await session.flush()
    return await get_separation_case(session, organization_id, separation_id)


async def calculate_fnf_settlement(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
) -> FullAndFinalSettlement:
    sep = await get_separation_case(session, organization_id, separation_id)
    if sep.status not in ("clearance_completed", "settled"):
        raise ConflictError("All department clearances must be completed before settlement")

    struct = await get_worker_salary_structure(session, organization_id, sep.worker_id)

    # Without a salary structure there is no rate to price leave or notice days with.
    daily_basic = (struct.basic_salary / Decimal("30.0")) if struct else Decimal("0.0")

    # Calculate encashable leave amount
    encashable_days = Decimal("0.0")
    encashable_plans_res = await session.execute(
        select(LeavePlan).where(
            LeavePlan.organization_id == organization_id,
            LeavePlan.is_encashable == True,
        )
    )
    for plan in encashable_plans_res.scalars().all():
        bal = await get_leave_balance(session, organization_id, sep.worker_id, plan.id)
        if bal > Decimal("0.0"):
            encashable_days += bal

    encashable_leaves_amount = (encashable_days * daily_basic).quantize(Decimal("0.01"))
    notice_shortfall_deduction = (Decimal(str(sep.notice_shortfall_days)) * daily_basic).quantize(Decimal("0.01"))
    unpaid_worked_days_amount = Decimal("0.0")

    net_payable = max(
        (unpaid_worked_days_amount + encashable_leaves_amount - notice_shortfall_deduction),
        Decimal("0.0"),
    ).quantize(Decimal("0.01"))

    # Check existing settlement or create new
    existing_res = await session.execute(
        select(FullAndFinalSettlement).where(
            FullAndFinalSettlement.organization_id == organization_id,
            FullAndFinalSettlement.separation_id == separation_id,
        )
    )
    settlement = existing_res.scalar_one_or_none()
    if not settlement:
        settlement = FullAndFinalSettlement(
            organization_id=organization_id,
            separation_id=separation_id,
            worker_id=sep.worker_id,
            unpaid_worked_days=Decimal("0.0"),
            unpaid_worked_days_amount=unpaid_worked_days_amount,
            encashable_leave_days=encashable_days,
            encashable_leaves_amount=encashable_leaves_amount,
            gratuity_amount=Decimal("0.0"),
            bonus_pending_amount=Decimal("0.0"),
            notice_shortfall_deduction=notice_shortfall_deduction,
            asset_damage_deductions=Decimal("0.0"),
            net_payable=net_payable,
            currency=struct.currency if struct else settings.default_currency,
            status="approved",
        )
        session.add(settlement)
    else:
        settlement.encashable_leave_days = encashable_days
        settlement.encashable_leaves_amount = encashable_leaves_amount
        settlement.notice_shortfall_deduction = notice_shortfall_deduction
        settlement.net_payable = net_payable
        settlement.currency = struct.currency if struct else settings.default_currency
        settlement.status = "approved"

    sep.status = "settled"
    await session.flush()
    await session.refresh(settlement)
    return settlement


async def finalize_exit(
    session: AsyncSession,
    organization_id: uuid.UUID,
    separation_id: uuid.UUID,
) -> SeparationCase:
    sep = await get_separation_case(session, organization_id, separation_id)
    if sep.status != "settled":
        raise ConflictError("Full-and-final settlement must be calculated before the exit is finalized")

    worker = await session.get(Worker, sep.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    sep.status = "exited"
    worker.status = "exited"
    await end_all_posts(session, worker, sep.agreed_lwd)
    await _debit_encashed_leave(session, sep)
    await queue_sync(session, worker)  # the login ends (also scheduled for the last working day)

    # Vacate position assignment
    assign_res = await session.execute(
        select(PositionAssignment).where(
            PositionAssignment.organization_id == organization_id,
            PositionAssignment.worker_id == worker.id,
            PositionAssignment.status == "active",
        )
    )
    for assignment in assign_res.scalars().all():
        assignment.status = "terminated"
        await session.flush()
        pos = await session.get(Position, assignment.position_id)
        if pos:
            await refresh_seat(session, pos)

    # Add exit milestone
    timeline = WorkerTimelineEvent(
        organization_id=organization_id,
        worker_id=worker.id,
        event_category="exit",
        title="Employment Concluded",
        description=f"Relieved from duty on {sep.agreed_lwd}. F&F settlement finalized.",
        effective_date=sep.agreed_lwd,
        new_state={"status": "exited"},
    )
    session.add(timeline)

    # Queue Outbox events for Identity deactivation and Document relieving letter
    session.add(
        Outbox(
            organization_id=organization_id,
            aggregate_type="worker",
            aggregate_id=worker.id,
            event_type="WorkerAccountDeactivated",
            payload={
                "worker_id": str(worker.id),
                "worker_code": worker.worker_code,
                "email": worker.work_email,
                "effective_date": str(sep.agreed_lwd),
            },
        )
    )

    session.add(
        Outbox(
            organization_id=organization_id,
            aggregate_type="worker",
            aggregate_id=worker.id,
            event_type="RelievingLetterRequested",
            payload={
                "worker_id": str(worker.id),
                "worker_code": worker.worker_code,
                "separation_code": sep.separation_code,
                "last_working_date": str(sep.agreed_lwd),
            },
        )
    )

    await session.flush()
    return await get_separation_case(session, organization_id, separation_id)
