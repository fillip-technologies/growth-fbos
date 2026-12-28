"""Payroll run calculation, salary structuring, and reimbursement settlement."""

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional
import uuid

from sqlalchemy import and_, desc, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import settings
from exceptions import ConflictError, PeopleServiceError, ValidationFailedError, WorkerNotFoundError
from models.absence import LeavePlan, LeaveRequest
from models.attendance import DailyAttendance, OvertimeRecord, WorkShift
from models.payroll import (
    LatePermission,
    PayrollDayDecision,
    PayrollPolicy,
    PayrollRun,
    Payslip,
    PayslipAdjustment,
    ReimbursementClaim,
    SalaryStructure,
)
from models.platform import Outbox
from models.progression import BonusDisbursement
from models.worker import Worker
from models.worker_post import WorkerPost
from schemas.payroll import (
    PayrollRunCreate,
    ReimbursementClaimCreate,
    SalaryStructureCreate,
)
from services import local_time
from services.codes import next_claim_code, next_payroll_code
from services.identity_client import IdentityClient
from services.payroll_rules import (
    AttendanceInput,
    DayDecisionInput,
    LatePermissionInput,
    LeaveInput,
    PolicyInput,
    ZERO,
    calculate_late_deduction,
    compute_payslip_money,
    evaluate_month_days,
    money,
)
from services.posts import allowance_lines_for_month
from services.work_calendar import calendar_month_rules

# Everyone still employed is paid, including probationers and those serving notice.
PAYABLE_WORKER_STATUSES = ("active", "probation", "on_leave", "noticed")
UNSET: Any = object()
_VALID_LATE_DECISIONS = (None, "allowed", "counted")
_VALID_ADJUSTMENT_KINDS = ("earning", "deduction")


@dataclass
class _RunCalculationContext:
    organization_id: uuid.UUID
    run: PayrollRun
    month_start: date
    month_end: date
    days_in_month: int
    payout_month: str
    policy: PolicyInput
    weekly_off_days: set[int]
    holiday_dates: set[date]
    default_shift: Optional[WorkShift]
    permissions: list[LatePermissionInput]
    salaries_by_worker: dict[uuid.UUID, list[SalaryStructure]]
    attendance_by_worker: dict[uuid.UUID, dict[date, AttendanceInput]]
    leaves_by_worker: dict[uuid.UUID, list[LeaveInput]]
    decisions_by_worker: dict[uuid.UUID, dict[date, DayDecisionInput]]
    overtime_by_worker: dict[uuid.UUID, list[OvertimeRecord]]
    claims_by_worker: dict[uuid.UUID, list[ReimbursementClaim]]
    bonuses_by_worker: dict[uuid.UUID, list[BonusDisbursement]]
    adjustments_by_worker: dict[uuid.UUID, list[PayslipAdjustment]]
    workers_with_post_allowances: set[uuid.UUID]


async def create_salary_structure(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: SalaryStructureCreate,
) -> SalaryStructure:
    worker = await session.get(Worker, data.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    if data.is_current:
        existing_res = await session.execute(
            select(SalaryStructure).where(
                SalaryStructure.organization_id == organization_id,
                SalaryStructure.worker_id == data.worker_id,
                SalaryStructure.is_current == True,
            )
        )
        for prev in existing_res.scalars().all():
            prev.is_current = False

    struct = SalaryStructure(
        organization_id=organization_id,
        worker_id=data.worker_id,
        currency=data.currency,
        basic_salary=data.basic_salary,
        hra=data.hra,
        special_allowance=data.special_allowance,
        pf_deduction=data.pf_deduction,
        pt_deduction=data.pt_deduction,
        tds_tax=data.tds_tax,
        gross_monthly=data.gross_monthly,
        annual_ctc=data.annual_ctc,
        effective_from=data.effective_from,
        is_current=data.is_current,
    )
    session.add(struct)
    await session.flush()
    await session.refresh(struct)
    return struct


async def get_worker_salary_structure(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> Optional[SalaryStructure]:
    result = await session.execute(
        select(SalaryStructure).where(
            SalaryStructure.organization_id == organization_id,
            SalaryStructure.worker_id == worker_id,
            SalaryStructure.is_current == True,
        ).order_by(desc(SalaryStructure.effective_from))
    )
    return result.scalars().first()


async def list_own_payslips(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> List[Payslip]:
    """The employee's payslips from runs already paid out, newest month first (a run still being worked on stays hidden)."""
    result = await session.execute(
        select(Payslip).where(
            Payslip.organization_id == organization_id,
            Payslip.worker_id == worker_id,
            Payslip.status == "paid",
        ).order_by(desc(Payslip.year), desc(Payslip.month))
    )
    return list(result.scalars().all())


async def pay_currency(session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID) -> str:
    """The currency the employee is paid in: their current salary's, or the default when they have none."""
    struct = await get_worker_salary_structure(session, organization_id, worker_id)
    return struct.currency if struct else settings.default_currency


async def salary_structure_as_of(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, as_of: date
) -> Optional[SalaryStructure]:
    """The structure in force on `as_of`: the latest one that took effect by then (a future one waits)."""
    result = await session.execute(
        select(SalaryStructure)
        .where(
            SalaryStructure.organization_id == organization_id,
            SalaryStructure.worker_id == worker_id,
            SalaryStructure.effective_from <= as_of,
        )
        .order_by(desc(SalaryStructure.effective_from), desc(SalaryStructure.created_at))
    )
    return result.scalars().first()


async def submit_reimbursement(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: ReimbursementClaimCreate,
) -> ReimbursementClaim:
    worker = await session.get(Worker, data.worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")

    claim_code = await next_claim_code(session, organization_id)
    claim = ReimbursementClaim(
        organization_id=organization_id,
        worker_id=data.worker_id,
        claim_code=claim_code,
        category=data.category,
        amount=data.amount,
        currency=data.currency or await pay_currency(session, organization_id, data.worker_id),
        spent_date=data.spent_date,
        receipt_doc_id=data.receipt_doc_id,
        description=data.description,
        status="submitted",
    )
    session.add(claim)
    await session.flush()
    await session.refresh(claim)
    return claim


async def list_reimbursements(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    worker_ids=None,
) -> List[ReimbursementClaim]:
    """`worker_ids` (a subquery) narrows the list to the employees the caller reaches."""
    query = select(ReimbursementClaim).where(ReimbursementClaim.organization_id == organization_id)
    if worker_ids is not None:
        query = query.where(ReimbursementClaim.worker_id.in_(worker_ids))
    if worker_id:
        query = query.where(ReimbursementClaim.worker_id == worker_id)
    if status:
        query = query.where(ReimbursementClaim.status == status)
    query = query.order_by(desc(ReimbursementClaim.spent_date))
    result = await session.execute(query)
    return list(result.scalars().all())


async def get_reimbursement(
    session: AsyncSession, organization_id: uuid.UUID, claim_id: uuid.UUID, lock: bool = False
) -> ReimbursementClaim:
    stmt = select(ReimbursementClaim).where(
        ReimbursementClaim.id == claim_id, ReimbursementClaim.organization_id == organization_id
    )
    claim = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if not claim:
        raise WorkerNotFoundError("Reimbursement claim not found")
    return claim


async def approve_reimbursement(
    session: AsyncSession,
    organization_id: uuid.UUID,
    claim_id: uuid.UUID,
    approver_id: uuid.UUID,
    approved: bool,
) -> ReimbursementClaim:
    claim = await get_reimbursement(session, organization_id, claim_id, lock=True)

    if claim.status != "submitted":
        raise ConflictError(f"Reimbursement claim is already {claim.status}")

    claim.status = "approved" if approved else "rejected"
    claim.approved_by = approver_id
    await session.flush()
    await session.refresh(claim)
    return claim


# ---------------------------------------------------------------------------
# Payroll calculation helpers (bulk loading + shared per-worker calculator)
# ---------------------------------------------------------------------------


def _month_bounds(year: int, month: int) -> tuple[date, date, int]:
    _, last_day = calendar.monthrange(year, month)
    return date(year, month, 1), date(year, month, last_day), last_day


def _is_worker_payable_for_month(worker: Worker, month_start: date, month_end: date) -> bool:
    if worker.date_of_joining > month_end:
        return False
    if worker.status in PAYABLE_WORKER_STATUSES:
        return True
    return (
        worker.status == "exited"
        and worker.last_working_date is not None
        and worker.last_working_date >= month_start
    )


async def _get_run_for_update(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
) -> PayrollRun:
    result = await session.execute(
        select(PayrollRun)
        .where(
            PayrollRun.id == run_id,
            PayrollRun.organization_id == organization_id,
        )
        .with_for_update()
        # A run already loaded in this session keeps its old status unless it is read again under the lock.
        .execution_options(populate_existing=True)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise WorkerNotFoundError("Payroll run not found")
    return run


async def _require_worker_in_org(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> Worker:
    result = await session.execute(
        select(Worker).where(
            Worker.id == worker_id,
            Worker.organization_id == organization_id,
        )
    )
    worker = result.scalar_one_or_none()
    if not worker:
        raise WorkerNotFoundError("Worker not found")
    return worker


async def _release_run_links(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    worker_id: Optional[uuid.UUID] = None,
) -> None:
    """Release approved claims and bonuses previously linked to this run so recalculation relinks cleanly."""
    claim_stmt = (
        update(ReimbursementClaim)
        .where(
            ReimbursementClaim.organization_id == organization_id,
            ReimbursementClaim.settled_in_payroll_run_id == run_id,
            ReimbursementClaim.status == "approved",
        )
        .values(settled_in_payroll_run_id=None)
    )
    bonus_stmt = (
        update(BonusDisbursement)
        .where(
            BonusDisbursement.organization_id == organization_id,
            BonusDisbursement.payroll_run_id == run_id,
            BonusDisbursement.status == "approved",
        )
        .values(payroll_run_id=None)
    )
    if worker_id is not None:
        claim_stmt = claim_stmt.where(ReimbursementClaim.worker_id == worker_id)
        bonus_stmt = bonus_stmt.where(BonusDisbursement.worker_id == worker_id)

    await session.execute(claim_stmt, execution_options={"synchronize_session": "fetch"})
    await session.execute(bonus_stmt, execution_options={"synchronize_session": "fetch"})
    await session.flush()


async def _load_policy(session: AsyncSession, organization_id: uuid.UUID) -> PolicyInput:
    row = (
        await session.execute(
            select(PayrollPolicy).where(PayrollPolicy.organization_id == organization_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return PolicyInput()
    return PolicyInput(
        late_method=row.late_method or "none",
        free_lates_per_month=int(row.free_lates_per_month or 0),
        lates_per_deduction=int(row.lates_per_deduction or 3),
        deduction_day_fraction=Decimal(str(row.deduction_day_fraction if row.deduction_day_fraction is not None else "0.50")),
        fixed_amount_per_late=Decimal(str(row.fixed_amount_per_late if row.fixed_amount_per_late is not None else "0.00")),
        half_day_cut=bool(row.half_day_cut),
    )


async def _load_default_shift(session: AsyncSession, organization_id: uuid.UUID) -> Optional[WorkShift]:
    result = await session.execute(
        select(WorkShift)
        .where(WorkShift.organization_id == organization_id)
        .order_by(WorkShift.is_default.desc(), WorkShift.created_at.asc())
        .limit(1)
    )
    return result.scalars().first()


async def _load_calculation_context(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run: PayrollRun,
    worker_ids: list[uuid.UUID],
    *,
    identity: Optional[IdentityClient] = None,
) -> _RunCalculationContext:
    month_start, month_end, days_in_month = _month_bounds(run.year, run.month)
    payout_month = f"{run.year}-{run.month:02d}"
    policy = await _load_policy(session, organization_id)
    cal_weekly_off, cal_holidays, _, _ = await calendar_month_rules(identity, organization_id, run.year, run.month)
    default_shift = await _load_default_shift(session, organization_id)

    salaries_by_worker: dict[uuid.UUID, list[SalaryStructure]] = defaultdict(list)
    attendance_by_worker: dict[uuid.UUID, dict[date, AttendanceInput]] = defaultdict(dict)
    leaves_by_worker: dict[uuid.UUID, list[LeaveInput]] = defaultdict(list)
    decisions_by_worker: dict[uuid.UUID, dict[date, DayDecisionInput]] = defaultdict(dict)
    overtime_by_worker: dict[uuid.UUID, list[OvertimeRecord]] = defaultdict(list)
    claims_by_worker: dict[uuid.UUID, list[ReimbursementClaim]] = defaultdict(list)
    bonuses_by_worker: dict[uuid.UUID, list[BonusDisbursement]] = defaultdict(list)
    adjustments_by_worker: dict[uuid.UUID, list[PayslipAdjustment]] = defaultdict(list)
    workers_with_post_allowances: set[uuid.UUID] = set()
    permissions: list[LatePermissionInput] = []

    if worker_ids:
        perm_rows = (
            await session.execute(
                select(LatePermission).where(
                    LatePermission.organization_id == organization_id,
                    LatePermission.start_date <= month_end,
                    LatePermission.end_date >= month_start,
                )
            )
        ).scalars().all()
        permissions = [
            LatePermissionInput(
                scope=p.scope,
                start_date=p.start_date,
                end_date=p.end_date,
                unit_id=p.unit_id,
                worker_id=p.worker_id,
                reason=p.reason or "",
            )
            for p in perm_rows
        ]

        salary_rows = (
            await session.execute(
                select(SalaryStructure)
                .where(
                    SalaryStructure.organization_id == organization_id,
                    SalaryStructure.worker_id.in_(worker_ids),
                    SalaryStructure.effective_from <= month_end,
                )
                .order_by(desc(SalaryStructure.effective_from), desc(SalaryStructure.created_at))
            )
        ).scalars().all()
        for row in salary_rows:
            salaries_by_worker[row.worker_id].append(row)

        att_rows = (
            await session.execute(
                select(DailyAttendance).where(
                    DailyAttendance.organization_id == organization_id,
                    DailyAttendance.worker_id.in_(worker_ids),
                    DailyAttendance.work_date >= month_start,
                    DailyAttendance.work_date <= month_end,
                )
            )
        ).scalars().all()
        for row in att_rows:
            attendance_by_worker[row.worker_id][row.work_date] = AttendanceInput(
                attendance_id=row.id,
                work_date=row.work_date,
                status=row.status,
                clock_in_time=row.clock_in_time,
                clock_out_time=row.clock_out_time,
                is_late=bool(row.is_late),
                late_minutes=int(row.late_minutes or 0),
            )

        leave_rows = (
            await session.execute(
                select(LeaveRequest, LeavePlan.name, LeavePlan.is_paid)
                .join(LeavePlan, LeavePlan.id == LeaveRequest.leave_plan_id)
                .where(
                    LeaveRequest.organization_id == organization_id,
                    LeavePlan.organization_id == organization_id,
                    LeaveRequest.worker_id.in_(worker_ids),
                    LeaveRequest.status == "approved",
                    LeaveRequest.start_date <= month_end,
                    LeaveRequest.end_date >= month_start,
                )
            )
        ).all()
        for req, plan_name, plan_is_paid in leave_rows:
            leaves_by_worker[req.worker_id].append(
                LeaveInput(
                    plan_name=plan_name,
                    is_paid=bool(plan_is_paid),
                    start_date=req.start_date,
                    end_date=req.end_date,
                    days_count=Decimal(str(req.days_count)),
                    day_part=req.day_part or "full_day",
                )
            )

        decision_rows = (
            await session.execute(
                select(PayrollDayDecision).where(
                    PayrollDayDecision.organization_id == organization_id,
                    PayrollDayDecision.worker_id.in_(worker_ids),
                    PayrollDayDecision.work_date >= month_start,
                    PayrollDayDecision.work_date <= month_end,
                )
            )
        ).scalars().all()
        for row in decision_rows:
            decisions_by_worker[row.worker_id][row.work_date] = DayDecisionInput(
                work_date=row.work_date,
                late_decision=row.late_decision,
                leave_paid=row.leave_paid,
                reason=row.reason,
            )

        ot_rows = (
            await session.execute(
                select(OvertimeRecord).where(
                    OvertimeRecord.organization_id == organization_id,
                    OvertimeRecord.worker_id.in_(worker_ids),
                    OvertimeRecord.work_date >= month_start,
                    OvertimeRecord.work_date <= month_end,
                    OvertimeRecord.status == "approved",
                    OvertimeRecord.compensation_type == "cash_overtime",
                )
            )
        ).scalars().all()
        for row in ot_rows:
            overtime_by_worker[row.worker_id].append(row)

        claim_rows = (
            await session.execute(
                select(ReimbursementClaim).where(
                    ReimbursementClaim.organization_id == organization_id,
                    ReimbursementClaim.worker_id.in_(worker_ids),
                    ReimbursementClaim.status == "approved",
                    ReimbursementClaim.settled_in_payroll_run_id.is_(None),
                    ReimbursementClaim.spent_date <= month_end,
                )
            )
        ).scalars().all()
        for row in claim_rows:
            claims_by_worker[row.worker_id].append(row)

        bonus_rows = (
            await session.execute(
                select(BonusDisbursement).where(
                    BonusDisbursement.organization_id == organization_id,
                    BonusDisbursement.worker_id.in_(worker_ids),
                    BonusDisbursement.status == "approved",
                    BonusDisbursement.payroll_run_id.is_(None),
                    BonusDisbursement.payout_month == payout_month,
                )
            )
        ).scalars().all()
        for row in bonus_rows:
            bonuses_by_worker[row.worker_id].append(row)

        adj_rows = (
            await session.execute(
                select(PayslipAdjustment).where(
                    PayslipAdjustment.organization_id == organization_id,
                    PayslipAdjustment.payroll_run_id == run.id,
                    PayslipAdjustment.worker_id.in_(worker_ids),
                )
            )
        ).scalars().all()
        for row in adj_rows:
            adjustments_by_worker[row.worker_id].append(row)

        post_worker_rows = (
            await session.execute(
                select(WorkerPost.worker_id).distinct().where(
                    WorkerPost.organization_id == organization_id,
                    WorkerPost.worker_id.in_(worker_ids),
                    WorkerPost.monthly_allowance.is_not(None),
                    WorkerPost.start_date <= month_end,
                    or_(WorkerPost.end_date.is_(None), WorkerPost.end_date >= month_start),
                )
            )
        ).scalars().all()
        workers_with_post_allowances = set(post_worker_rows)

    return _RunCalculationContext(
        organization_id=organization_id,
        run=run,
        month_start=month_start,
        month_end=month_end,
        days_in_month=days_in_month,
        payout_month=payout_month,
        policy=policy,
        weekly_off_days=set(cal_weekly_off),
        holiday_dates=cal_holidays,
        default_shift=default_shift,
        permissions=permissions,
        salaries_by_worker=salaries_by_worker,
        attendance_by_worker=attendance_by_worker,
        leaves_by_worker=leaves_by_worker,
        decisions_by_worker=decisions_by_worker,
        overtime_by_worker=overtime_by_worker,
        claims_by_worker=claims_by_worker,
        bonuses_by_worker=bonuses_by_worker,
        adjustments_by_worker=adjustments_by_worker,
        workers_with_post_allowances=workers_with_post_allowances,
    )


def _salary_as_of_from_list(structures: list[SalaryStructure], as_of: date) -> Optional[SalaryStructure]:
    # List is already ordered by (effective_from DESC, created_at DESC).
    return next((s for s in structures if s.effective_from <= as_of), None)


async def _compute_worker_payslip(
    session: AsyncSession,
    ctx: _RunCalculationContext,
    worker: Worker,
    existing: Optional[Payslip] = None,
) -> Optional[Payslip]:
    """Compute (and create or update in place) one worker's payslip, linking claims and bonuses."""
    if not _is_worker_payable_for_month(worker, ctx.month_start, ctx.month_end):
        return None

    employed_from = max(ctx.month_start, worker.date_of_joining)
    employed_to = min(ctx.month_end, worker.last_working_date) if worker.last_working_date else ctx.month_end
    if employed_from > employed_to:
        return None

    struct = _salary_as_of_from_list(ctx.salaries_by_worker.get(worker.id, []), employed_to)
    if struct is None:
        return None

    basic_salary = Decimal(str(struct.basic_salary))
    hra = Decimal(str(struct.hra or 0))
    special_allowance = Decimal(str(struct.special_allowance or 0))
    pf_deduction = Decimal(str(struct.pf_deduction or 0))
    pt_deduction = Decimal(str(struct.pt_deduction or 0))
    tds_tax = Decimal(str(struct.tds_tax or 0))

    day_eval = evaluate_month_days(
        worker_id=worker.id,
        worker_unit_id=worker.unit_id,
        employed_from=employed_from,
        employed_to=employed_to,
        policy=ctx.policy,
        weekly_off_days=ctx.weekly_off_days,
        holiday_dates=ctx.holiday_dates,
        attendance_by_date=ctx.attendance_by_worker.get(worker.id, {}),
        leaves=ctx.leaves_by_worker.get(worker.id, []),
        decisions_by_date=ctx.decisions_by_worker.get(worker.id, {}),
        permissions=ctx.permissions,
        today=date.today(),
    )

    employed_days = Decimal((employed_to - employed_from).days + 1)
    payable_days = max(employed_days - day_eval.unpaid_days, Decimal("0"))
    prorate_ratio = payable_days / Decimal(ctx.days_in_month)

    hourly_rate = (basic_salary / Decimal(ctx.days_in_month)) / Decimal("8.0")
    overtime_pay = sum(
        (
            Decimal(str(ot.rounded_overtime_hours)) * hourly_rate * Decimal(str(ot.rate_multiplier))
            for ot in ctx.overtime_by_worker.get(worker.id, [])
        ),
        Decimal("0"),
    )

    reimbursements_pay = Decimal("0")
    for claim in ctx.claims_by_worker.get(worker.id, []):
        if claim.currency == struct.currency:
            reimbursements_pay += Decimal(str(claim.amount))
            claim.settled_in_payroll_run_id = ctx.run.id

    bonus_pay = Decimal("0")
    for bonus in ctx.bonuses_by_worker.get(worker.id, []):
        if bonus.currency == struct.currency:
            bonus_pay += Decimal(str(bonus.amount))
            bonus.payroll_run_id = ctx.run.id

    raw_post_lines: list[dict] = []
    if worker.id in ctx.workers_with_post_allowances:
        raw_post_lines = await allowance_lines_for_month(session, worker.id, ctx.month_start, ctx.month_end)
    post_allowance_base = sum((Decimal(line["amount"]) for line in raw_post_lines), Decimal("0"))
    post_lines = [
        {**line, "amount": str(money(Decimal(line["amount"]) * prorate_ratio))}
        for line in raw_post_lines
    ]
    post_allowance_earned = sum((Decimal(line["amount"]) for line in post_lines), ZERO)

    adjustments = ctx.adjustments_by_worker.get(worker.id, [])
    adj_earnings = sum((Decimal(str(a.amount)) for a in adjustments if a.kind == "earning"), Decimal("0"))
    adj_deductions = sum((Decimal(str(a.amount)) for a in adjustments if a.kind == "deduction"), Decimal("0"))

    shift_full_day_hours = (
        Decimal(str(ctx.default_shift.full_day_hours))
        if ctx.default_shift is not None and ctx.default_shift.full_day_hours
        else None
    )
    late_deduction = calculate_late_deduction(
        policy=ctx.policy,
        basic_salary=basic_salary,
        hra=hra,
        special_allowance=special_allowance,
        days_in_month=ctx.days_in_month,
        counted_lates=day_eval.late_count,
        counted_late_minutes=day_eval.counted_late_minutes,
        shift_full_day_hours=shift_full_day_hours,
    )

    calc = compute_payslip_money(
        employed_days=employed_days,
        unpaid_days=day_eval.unpaid_days,
        days_in_month=ctx.days_in_month,
        basic_salary=basic_salary,
        hra=hra,
        special_allowance=special_allowance,
        pf_deduction=pf_deduction,
        pt_deduction=pt_deduction,
        tds_tax=tds_tax,
        overtime_pay=overtime_pay,
        reimbursements_pay=reimbursements_pay,
        bonus_pay=bonus_pay,
        post_allowance_base=post_allowance_base,
        post_allowance_earned=post_allowance_earned,
        late_deduction=late_deduction,
        adjustment_earnings=adj_earnings,
        adjustment_deductions=adj_deductions,
    )

    slip = existing or Payslip(
        organization_id=ctx.organization_id,
        payroll_run_id=ctx.run.id,
        worker_id=worker.id,
        year=ctx.run.year,
        month=ctx.run.month,
        status="generated",
    )
    slip.payable_days = calc.payable_days
    slip.unpaid_days = calc.unpaid_days
    slip.basic_earned = calc.basic_earned
    slip.allowances_earned = calc.allowances_earned
    slip.overtime_pay = calc.overtime_pay
    slip.reimbursements_pay = calc.reimbursements_pay
    slip.bonus_pay = calc.bonus_pay
    slip.post_allowance_pay = calc.post_allowance_pay
    slip.post_allowance_lines = post_lines or None
    slip.late_count = day_eval.late_count
    slip.late_allowed_count = day_eval.late_allowed_count
    slip.half_days = day_eval.half_days
    slip.unpaid_leave_days = day_eval.unpaid_leave_days
    slip.attendance_cut = calc.attendance_cut
    slip.late_deduction = calc.late_deduction
    slip.adjustment_earnings = calc.adjustment_earnings
    slip.adjustment_deductions = calc.adjustment_deductions
    slip.day_lines = day_eval.day_lines
    slip.gross_earned = calc.gross_earned
    slip.pf_amount = calc.pf_amount
    slip.pt_amount = calc.pt_amount
    slip.tds_amount = calc.tds_amount
    slip.total_deductions = calc.total_deductions
    slip.net_payable = calc.net_payable
    slip.currency = struct.currency

    if existing is None:
        session.add(slip)
    return slip


async def _refresh_run_totals(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run: PayrollRun,
) -> None:
    slips = (
        await session.execute(
            select(Payslip).where(
                Payslip.organization_id == organization_id,
                Payslip.payroll_run_id == run.id,
            )
        )
    ).scalars().all()
    run.total_workers = len(slips)
    run.total_gross = money(sum((Decimal(str(s.gross_earned or 0)) for s in slips), ZERO))
    run.total_net = money(sum((Decimal(str(s.net_payable or 0)) for s in slips), ZERO))
    run.total_deductions = money(sum((Decimal(str(s.total_deductions or 0)) for s in slips), ZERO))


async def _populate_run_payslips(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run: PayrollRun,
    *,
    identity: Optional[IdentityClient] = None,
) -> None:
    month_start, month_end, _ = _month_bounds(run.year, run.month)
    workers = (
        await session.execute(
            select(Worker).where(
                Worker.organization_id == organization_id,
                Worker.date_of_joining <= month_end,
                or_(
                    Worker.status.in_(PAYABLE_WORKER_STATUSES),
                    and_(Worker.status == "exited", Worker.last_working_date >= month_start),
                ),
            )
        )
    ).scalars().all()

    existing_slips = (
        await session.execute(
            select(Payslip).where(
                Payslip.organization_id == organization_id,
                Payslip.payroll_run_id == run.id,
            )
        )
    ).scalars().all()
    existing_by_worker = {s.worker_id: s for s in existing_slips}

    ctx = await _load_calculation_context(
        session,
        organization_id,
        run,
        [w.id for w in workers],
        identity=identity,
    )

    kept_worker_ids: set[uuid.UUID] = set()
    for worker in workers:
        slip = await _compute_worker_payslip(
            session,
            ctx,
            worker,
            existing=existing_by_worker.get(worker.id),
        )
        if slip is not None:
            kept_worker_ids.add(worker.id)

    for worker_id, old_slip in existing_by_worker.items():
        if worker_id not in kept_worker_ids:
            await session.delete(old_slip)

    await session.flush()
    await _refresh_run_totals(session, organization_id, run)
    run.calculated_at = datetime.now(timezone.utc)
    await session.flush()
    session.expire(run, ["payslips"])


# ---------------------------------------------------------------------------
# Public payroll run operations
# ---------------------------------------------------------------------------


async def calculate_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    data: PayrollRunCreate,
    *,
    identity: Optional[IdentityClient] = None,
) -> PayrollRun:
    """Create a monthly payroll run and calculate payslips for all payable employees."""
    month_start, _, _ = _month_bounds(data.year, data.month)

    existing = await session.execute(
        select(PayrollRun).where(
            PayrollRun.organization_id == organization_id,
            PayrollRun.year == data.year,
            PayrollRun.month == data.month,
        )
    )
    if existing.first():
        raise ConflictError(f"Payroll run for {data.year}-{data.month:02d} already exists")
    if month_start > date.today():
        raise ValidationFailedError("month", "A payroll run cannot be calculated for a month that has not started")

    payroll_code = await next_payroll_code(session, organization_id, data.year, data.month)
    payroll_run = PayrollRun(
        organization_id=organization_id,
        payroll_code=payroll_code,
        year=data.year,
        month=data.month,
        status="calculated",
        processed_by=user_id,
    )
    try:
        async with session.begin_nested():
            session.add(payroll_run)
            await session.flush()
    except IntegrityError:
        raise ConflictError(f"Payroll run for {data.year}-{data.month:02d} already exists") from None

    await _populate_run_payslips(session, organization_id, payroll_run, identity=identity)
    return await get_payroll_run(session, organization_id, payroll_run.id)


async def recalculate_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    identity: Optional[IdentityClient] = None,
) -> PayrollRun:
    """Recalculate all payslips in place, releasing and relinking claims and bonuses."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be recalculated (current status: {run.status})")

    await _release_run_links(session, organization_id, run.id)
    await _populate_run_payslips(session, organization_id, run, identity=identity)
    return await get_payroll_run(session, organization_id, run.id)


async def _recalculate_worker_locked(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run: PayrollRun,
    worker_id: uuid.UUID,
    *,
    identity: Optional[IdentityClient] = None,
) -> Optional[Payslip]:
    worker = await _require_worker_in_org(session, organization_id, worker_id)
    await _release_run_links(session, organization_id, run.id, worker_id=worker.id)

    existing_slip = (
        await session.execute(
            select(Payslip).where(
                Payslip.organization_id == organization_id,
                Payslip.payroll_run_id == run.id,
                Payslip.worker_id == worker.id,
            )
        )
    ).scalar_one_or_none()

    ctx = await _load_calculation_context(
        session,
        organization_id,
        run,
        [worker.id],
        identity=identity,
    )
    updated_slip = await _compute_worker_payslip(session, ctx, worker, existing=existing_slip)
    if updated_slip is None and existing_slip is not None:
        await session.delete(existing_slip)

    await session.flush()
    await _refresh_run_totals(session, organization_id, run)
    await session.flush()
    session.expire(run, ["payslips"])
    return updated_slip


async def recalculate_worker(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    worker_id: uuid.UUID,
    *,
    identity: Optional[IdentityClient] = None,
) -> Optional[Payslip]:
    """Recalculate one worker's payslip inside a calculated run and refresh run totals."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be changed (current status: {run.status})")
    return await _recalculate_worker_locked(session, organization_id, run, worker_id, identity=identity)


async def approve_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    user_id: uuid.UUID,
) -> PayrollRun:
    """Move a calculated run to approved. Legacy runs without calculated_at must be recalculated first."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be approved (current status: {run.status})")
    if run.calculated_at is None:
        raise ConflictError(
            "This payroll run must be recalculated before it can be approved",
            code="RECALCULATION_REQUIRED",
        )

    run.status = "approved"
    run.approved_by = user_id
    run.approved_at = datetime.now(timezone.utc)
    await session.flush()
    return await get_payroll_run(session, organization_id, run.id)


async def reopen_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
) -> PayrollRun:
    """Reopen an approved run back to calculated so HR can edit and recalculate it."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "approved":
        raise ConflictError(f"Only an approved payroll run can be reopened (current status: {run.status})")

    run.status = "calculated"
    run.approved_by = None
    run.approved_at = None
    await session.flush()
    return await get_payroll_run(session, organization_id, run.id)


async def set_day_decision(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    worker_id: uuid.UUID,
    work_date: date,
    user_id: uuid.UUID,
    *,
    late_decision: Any = UNSET,
    leave_paid: Any = UNSET,
    reason: Optional[str] = None,
    identity: Optional[IdentityClient] = None,
) -> Optional[Payslip]:
    """Set or clear HR's late/leave override for one worker's day, then recalculate that worker."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be changed (current status: {run.status})")
    await _require_worker_in_org(session, organization_id, worker_id)

    month_start, month_end, _ = _month_bounds(run.year, run.month)
    if not (month_start <= work_date <= month_end):
        raise ValidationFailedError("work_date", "Date must fall within the payroll run month")

    if late_decision is not UNSET and late_decision not in _VALID_LATE_DECISIONS:
        raise ValidationFailedError("late_decision", "Must be 'allowed', 'counted', or null")
    if leave_paid is not UNSET and leave_paid is not None and not isinstance(leave_paid, bool):
        raise ValidationFailedError("leave_paid", "Must be true, false, or null")

    decision = (
        await session.execute(
            select(PayrollDayDecision).where(
                PayrollDayDecision.organization_id == organization_id,
                PayrollDayDecision.worker_id == worker_id,
                PayrollDayDecision.work_date == work_date,
            )
        )
    ).scalar_one_or_none()

    if decision is None:
        decision = PayrollDayDecision(
            organization_id=organization_id,
            worker_id=worker_id,
            work_date=work_date,
            decided_by=user_id,
        )
        session.add(decision)

    if late_decision is not UNSET:
        decision.late_decision = late_decision
    if leave_paid is not UNSET:
        decision.leave_paid = leave_paid
    if reason is not None:
        decision.reason = reason
    decision.decided_by = user_id

    if decision.late_decision is None and decision.leave_paid is None:
        await session.delete(decision)

    await session.flush()
    return await _recalculate_worker_locked(session, organization_id, run, worker_id, identity=identity)


async def add_adjustment(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    worker_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    kind: str,
    label: str,
    amount: Decimal | int | str,
    reason: Optional[str] = None,
    identity: Optional[IdentityClient] = None,
) -> PayslipAdjustment:
    """Add a one-off earning or deduction to (run, worker) and recalculate that worker."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be changed (current status: {run.status})")
    await _require_worker_in_org(session, organization_id, worker_id)

    if kind not in _VALID_ADJUSTMENT_KINDS:
        raise ValidationFailedError("kind", "Must be 'earning' or 'deduction'")
    clean_label = (label or "").strip()
    if not clean_label or len(clean_label) > 128:
        raise ValidationFailedError("label", "Label must be between 1 and 128 characters")
    try:
        amt = money(amount)
    except (InvalidOperation, ValueError):
        raise ValidationFailedError("amount", "Amount must be a valid number") from None
    if amt <= ZERO:
        raise ValidationFailedError("amount", "Amount must be greater than zero")
    has_payslip = await session.scalar(
        select(Payslip.id).where(
            Payslip.organization_id == organization_id,
            Payslip.payroll_run_id == run.id,
            Payslip.worker_id == worker_id,
        )
    )
    if has_payslip is None:
        raise ConflictError("This employee has no payslip in this payroll run", code="NO_PAYSLIP")

    adjustment = PayslipAdjustment(
        organization_id=organization_id,
        payroll_run_id=run.id,
        worker_id=worker_id,
        kind=kind,
        label=clean_label,
        amount=amt,
        reason=reason,
        created_by=user_id,
    )
    session.add(adjustment)
    await session.flush()
    await _recalculate_worker_locked(session, organization_id, run, worker_id, identity=identity)
    return adjustment


async def remove_adjustment(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    worker_id: uuid.UUID,
    adjustment_id: uuid.UUID,
    *,
    identity: Optional[IdentityClient] = None,
) -> Optional[Payslip]:
    """Delete a one-off adjustment from (run, worker) and recalculate that worker."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "calculated":
        raise ConflictError(f"Only a calculated payroll run can be changed (current status: {run.status})")

    adjustment = (
        await session.execute(
            select(PayslipAdjustment).where(
                PayslipAdjustment.id == adjustment_id,
                PayslipAdjustment.organization_id == organization_id,
                PayslipAdjustment.payroll_run_id == run.id,
                PayslipAdjustment.worker_id == worker_id,
            )
        )
    ).scalar_one_or_none()
    if adjustment is None:
        raise PeopleServiceError(404, "ADJUSTMENT_NOT_FOUND", "Adjustment not found")

    await session.delete(adjustment)
    await session.flush()
    return await _recalculate_worker_locked(session, organization_id, run, worker_id, identity=identity)


async def _attach_posting_status(
    session: AsyncSession, organization_id: uuid.UUID, runs: list[PayrollRun]
) -> None:
    if not runs:
        return
    run_ids = [r.id for r in runs]
    rows = (
        await session.execute(
            select(Outbox)
            .where(
                Outbox.organization_id == organization_id,
                Outbox.aggregate_type == "payroll_run",
                Outbox.event_type == "PayrollDisbursed",
                Outbox.aggregate_id.in_(run_ids),
            )
            .order_by(Outbox.created_at.desc())
        )
    ).scalars().all()
    latest: dict[uuid.UUID, Outbox] = {}
    for row in rows:
        latest.setdefault(row.aggregate_id, row)
    for run in runs:
        outbox = latest.get(run.id)
        if outbox is None:
            run.posting_status = None
            run.posting_error = None
        elif outbox.published_at is not None:
            run.posting_status = "posted"
            run.posting_error = None
        elif outbox.last_error:
            # Show "failed" only for permanent 4xx refusals (not 404/429 or transient network/5xx retries, R5.3).
            is_refusal = (
                outbox.last_error.startswith("HTTP 4")
                and not outbox.last_error.startswith(("HTTP 404", "HTTP 429"))
            )
            if is_refusal:
                run.posting_status = "failed"
                run.posting_error = outbox.last_error
            else:
                run.posting_status = "pending"
                run.posting_error = None
        else:
            run.posting_status = "pending"
            run.posting_error = None


async def get_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
) -> PayrollRun:
    result = await session.execute(
        select(PayrollRun)
        .options(selectinload(PayrollRun.payslips))
        .where(
            PayrollRun.id == run_id,
            PayrollRun.organization_id == organization_id,
        )
        .execution_options(populate_existing=True)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise WorkerNotFoundError("Payroll run not found")
    await _attach_posting_status(session, organization_id, [run])
    return run


async def list_payroll_runs(
    session: AsyncSession,
    organization_id: uuid.UUID,
) -> List[PayrollRun]:
    result = await session.execute(
        select(PayrollRun)
        .where(PayrollRun.organization_id == organization_id)
        .order_by(desc(PayrollRun.year), desc(PayrollRun.month))
    )
    runs = list(result.scalars().all())
    await _attach_posting_status(session, organization_id, runs)
    return runs


async def disburse_payroll_run(
    session: AsyncSession,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    identity: Optional[IdentityClient] = None,
) -> PayrollRun:
    """Disburse an approved payroll run, paying only its linked claims and bonuses."""
    run = await _get_run_for_update(session, organization_id, run_id)
    if run.status != "approved":
        raise ConflictError(f"Payroll run must be approved before disbursing (current status: {run.status})")

    slips = (
        await session.execute(
            select(Payslip).where(
                Payslip.organization_id == organization_id,
                Payslip.payroll_run_id == run.id,
            )
        )
    ).scalars().all()

    run.status = "disbursed"
    for slip in slips:
        slip.status = "paid"

    zone = (
        await local_time.organization_zone(identity, organization_id)
        if identity is not None
        else local_time.zone_named(None)
    )
    disbursed_date = datetime.now(timezone.utc).astimezone(zone).date()

    # What the run paid out is settled now, not when it was calculated.
    claims = await session.execute(
        select(ReimbursementClaim).where(
            ReimbursementClaim.organization_id == organization_id,
            ReimbursementClaim.settled_in_payroll_run_id == run.id,
            ReimbursementClaim.status == "approved",
        )
    )
    reimbursements_by_category: dict[str, Decimal] = {}
    for claim in claims.scalars().all():
        claim.status = "settled"
        reimbursements_by_category[claim.category] = (
            reimbursements_by_category.get(claim.category, ZERO) + Decimal(str(claim.amount))
        )

    # Only bonuses linked to this run are paid; bonuses approved later stay approved until recalculated.
    bonuses = await session.execute(
        select(BonusDisbursement).where(
            BonusDisbursement.organization_id == organization_id,
            BonusDisbursement.payroll_run_id == run.id,
            BonusDisbursement.status == "approved",
        )
    )
    for bonus in bonuses.scalars().all():
        bonus.status = "paid"

    total_pf = money(sum((Decimal(str(slip.pf_amount or 0)) for slip in slips), ZERO))
    total_pt = money(sum((Decimal(str(slip.pt_amount or 0)) for slip in slips), ZERO))
    total_tds = money(sum((Decimal(str(slip.tds_amount or 0)) for slip in slips), ZERO))
    total_bonus = money(sum((Decimal(str(slip.bonus_pay or 0)) for slip in slips), ZERO))

    # Queue Outbox event (relayed to Money /internal/payroll-postings). Keep exact payload shape.
    session.add(
        Outbox(
            organization_id=organization_id,
            aggregate_type="payroll_run",
            aggregate_id=run.id,
            event_type="PayrollDisbursed",
            payload={
                "run_id": str(run.id),
                "organization_id": str(organization_id),
                "payroll_code": run.payroll_code,
                "year": run.year,
                "month": run.month,
                "disbursed_date": disbursed_date.isoformat(),
                "total_gross": str(money(run.total_gross or 0)),
                "reimbursements_by_category": {
                    cat: str(money(amt)) for cat, amt in sorted(reimbursements_by_category.items())
                },
                "total_bonus": str(total_bonus),
                "total_pf": str(total_pf),
                "total_pt": str(total_pt),
                "total_tds": str(total_tds),
                "total_net": str(money(run.total_net or 0)),
                "workers_count": run.total_workers,
            },
        )
    )

    await session.flush()
    session.expire(run, ["payslips"])
    return await get_payroll_run(session, organization_id, run.id)
