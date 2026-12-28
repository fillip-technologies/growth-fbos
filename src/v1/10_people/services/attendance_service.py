"""Attendance, shift scheduling, and enterprise overtime engine."""

from collections import defaultdict
import uuid
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import List, Optional, Tuple

from sqlalchemy import desc, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ConflictError, ValidationFailedError, WorkerNotFoundError
from models.absence import LeaveRequest
from models.attendance import (
    AttendanceRegularization,
    DailyAttendance,
    OvertimeRecord,
    WorkShift,
)
from models.worker import Worker
from schemas.attendance import (
    AttendanceRecordCreate,
    AttendanceRegularizationCreate,
    ClockInRequest,
    ClockOutRequest,
    OvertimeClaimCreate,
    WorkShiftCreate,
)
from services.leave_rules import is_half_day_request
from services.local_time import local_wall_time, to_utc, zone_named
from services.work_calendar import evaluate_lateness


def calculate_overtime(shift: WorkShift, clock_out: datetime, working_minutes: Optional[int] = None) -> Tuple[int, Decimal]:
    """
    Workday / UKG benchmarked overtime calculation:
    Gate 1: 30-minute qualification threshold.
            Incidental departures (<30 min) yield 0 overtime hours.
    Gate 2: 15-minute interval rounding (7/8-minute rule).
            30-37m -> 0.5h, 38-52m -> 0.75h, 53-67m -> 1.0h.
    """
    if not shift.is_overtime_eligible:
        return 0, Decimal("0.0")

    clock_out_naive = clock_out.replace(tzinfo=None) if clock_out.tzinfo else clock_out
    shift_end = datetime.combine(clock_out_naive.date(), shift.end_time)
    raw_minutes = int((clock_out_naive - shift_end).total_seconds() / 60)
    if working_minutes is not None:
        # Staying late only makes up for arriving late: overtime is time beyond a full day's work.
        beyond_full_day = working_minutes - int(Decimal(shift.full_day_hours) * 60)
        raw_minutes = min(raw_minutes, beyond_full_day)

    if raw_minutes < shift.min_overtime_threshold_minutes:
        return max(raw_minutes, 0), Decimal("0.0")

    interval = shift.overtime_rounding_interval_minutes
    intervals = round(raw_minutes / float(interval))
    rounded_hours = (Decimal(intervals * interval) / Decimal(60)).quantize(Decimal("0.01"))
    return raw_minutes, rounded_hours


async def _require_worker(session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID) -> Worker:
    worker = await session.get(Worker, worker_id)
    if not worker or worker.organization_id != organization_id:
        raise WorkerNotFoundError("Worker not found")
    return worker



async def create_shift(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: WorkShiftCreate,
) -> WorkShift:
    if data.is_default:
        # One default shift: the new one takes over.
        await session.execute(
            update(WorkShift)
            .where(WorkShift.organization_id == organization_id, WorkShift.is_default == True)
            .values(is_default=False)
        )
    shift = WorkShift(
        organization_id=organization_id,
        name=data.name,
        start_time=data.start_time,
        end_time=data.end_time,
        grace_period_minutes=data.grace_period_minutes,
        half_day_hours=data.half_day_hours,
        full_day_hours=data.full_day_hours,
        min_overtime_threshold_minutes=data.min_overtime_threshold_minutes,
        overtime_rounding_interval_minutes=data.overtime_rounding_interval_minutes,
        is_overtime_eligible=data.is_overtime_eligible,
        is_default=data.is_default,
    )
    session.add(shift)
    await session.flush()
    await session.refresh(shift)
    return shift



async def list_shifts(
    session: AsyncSession,
    organization_id: uuid.UUID,
) -> List[WorkShift]:
    result = await session.execute(
        select(WorkShift)
        .where(WorkShift.organization_id == organization_id)
        .order_by(WorkShift.name.asc())
    )
    return list(result.scalars().all())


async def get_default_shift(
    session: AsyncSession,
    organization_id: uuid.UUID,
) -> Optional[WorkShift]:
    # The default shift; without one, the oldest. Ordered, so the answer is the same every time.
    result = await session.execute(
        select(WorkShift)
        .where(WorkShift.organization_id == organization_id)
        .order_by(WorkShift.is_default.desc(), WorkShift.created_at.asc())
        .limit(1)
    )
    return result.scalars().first()


def calculate_lateness(
    work_date: date,
    local_in: datetime,
    shift: Optional[WorkShift],
    approved_leaves: List[LeaveRequest],
) -> Tuple[bool, int]:
    """
    Compute (is_late, late_minutes) in organization local time.
    A full-day approved leave excuses the day (legacy one-day requests with days_count < 1 have
    an unknown half and do not); part-day windows covering the expected start shift it forward
    (chaining adjacent windows), and grace applies after that.
    """
    if shift is None:
        return False, 0

    for leave in approved_leaves:
        day_part = leave.day_part or "full_day"
        if day_part == "full_day" and not is_half_day_request(
            day_part, leave.start_date, leave.end_date, leave.days_count
        ):
            return False, 0

    expected_start = datetime.combine(work_date, shift.start_time)
    windows = sorted(
        (
            datetime.combine(work_date, leave.start_time),
            datetime.combine(work_date, leave.end_time),
        )
        for leave in approved_leaves
        if leave.start_time is not None and leave.end_time is not None and leave.end_time > leave.start_time
    )
    for win_start, win_end in windows:
        if win_start <= expected_start < win_end:
            expected_start = win_end

    diff_minutes = int((local_in - expected_start).total_seconds() / 60)
    if diff_minutes > (shift.grace_period_minutes or 0):
        return True, diff_minutes
    return False, 0


async def _approved_leaves_for_range(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    start_date: date,
    end_date: date,
) -> List[LeaveRequest]:
    rows = await session.execute(
        select(LeaveRequest).where(
            LeaveRequest.organization_id == organization_id,
            LeaveRequest.worker_id == worker_id,
            LeaveRequest.status == "approved",
            LeaveRequest.start_date <= end_date,
            LeaveRequest.end_date >= start_date,
        )
    )
    return list(rows.scalars().all())


async def recompute_app_attendance_lateness(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    start_date: date,
    end_date: date,
    zone: ZoneInfo,
) -> None:
    """Recompute is_late/late_minutes for existing source='app' clock-ins on the covered dates."""
    att_rows = (
        await session.execute(
            select(DailyAttendance).where(
                DailyAttendance.organization_id == organization_id,
                DailyAttendance.worker_id == worker_id,
                DailyAttendance.source == "app",
                DailyAttendance.clock_in_time.is_not(None),
                DailyAttendance.work_date >= start_date,
                DailyAttendance.work_date <= end_date,
            )
        )
    ).scalars().all()
    if not att_rows:
        return

    default_shift = await get_default_shift(session, organization_id)
    shift_ids = {att.shift_id for att in att_rows if att.shift_id is not None}
    shifts_by_id: dict[uuid.UUID, WorkShift] = {}
    if shift_ids:
        shift_rows = (
            await session.execute(
                select(WorkShift).where(
                    WorkShift.organization_id == organization_id,
                    WorkShift.id.in_(shift_ids),
                )
            )
        ).scalars().all()
        shifts_by_id = {s.id: s for s in shift_rows}

    leaves = await _approved_leaves_for_range(session, organization_id, worker_id, start_date, end_date)
    leaves_by_date: dict[date, List[LeaveRequest]] = defaultdict(list)
    for att in att_rows:
        leaves_by_date[att.work_date] = [
            lv for lv in leaves if lv.start_date <= att.work_date <= lv.end_date
        ]

    for att in att_rows:
        shift = shifts_by_id.get(att.shift_id) if att.shift_id else default_shift
        if shift is None:
            shift = default_shift
        local_in = local_wall_time(att.clock_in_time, zone)
        is_late, late_minutes = calculate_lateness(
            att.work_date, local_in, shift, leaves_by_date[att.work_date]
        )
        att.is_late = is_late
        att.late_minutes = late_minutes


async def clock_in(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: ClockInRequest,
    zone: Optional[ZoneInfo] = None,
) -> DailyAttendance:
    """Kept in UTC; the day and lateness are the organization's local ones (`zone`; services/local_time.py)."""
    await _require_worker(session, organization_id, data.worker_id)
    zone = zone or zone_named(None)

    clock_in_dt = to_utc(data.clock_in_time or datetime.now(timezone.utc), zone)
    local_in = local_wall_time(clock_in_dt, zone)
    work_date = local_in.date()

    # Check for existing record
    existing = await session.execute(
        select(DailyAttendance).where(
            DailyAttendance.organization_id == organization_id,
            DailyAttendance.worker_id == data.worker_id,
            DailyAttendance.work_date == work_date,
        )
    )
    att = existing.scalar_one_or_none()

    shift = await get_default_shift(session, organization_id)
    approved_leaves = await _approved_leaves_for_range(
        session, organization_id, data.worker_id, work_date, work_date
    )
    is_late, late_minutes = calculate_lateness(work_date, local_in, shift, approved_leaves)


    if not att:
        att = DailyAttendance(
            organization_id=organization_id,
            worker_id=data.worker_id,
            shift_id=shift.id if shift else None,
            work_date=work_date,
            clock_in_time=clock_in_dt,
            is_late=is_late,
            late_minutes=late_minutes,
            status="present",
            source="app",
            work_location=data.work_location,
        )
        try:
            async with session.begin_nested():
                session.add(att)
                await session.flush()
        except IntegrityError:
            raise ConflictError("Attendance for this day was recorded at the same moment; try again") from None
    else:
        att.clock_in_time = clock_in_dt
        att.is_late = is_late
        att.late_minutes = late_minutes
        if data.work_location is not None:
            att.work_location = data.work_location

    await session.flush()
    await session.refresh(att)
    return att



async def clock_out(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: ClockOutRequest,
    zone: Optional[ZoneInfo] = None,
) -> DailyAttendance:
    """Kept in UTC; the day and overtime are the organization's local ones (`zone`; services/local_time.py)."""
    await _require_worker(session, organization_id, data.worker_id)
    zone = zone or zone_named(None)

    clock_out_dt = to_utc(data.clock_out_time or datetime.now(timezone.utc), zone)
    local_out = local_wall_time(clock_out_dt, zone)
    work_date = local_out.date()

    existing = await session.execute(
        select(DailyAttendance).where(
            DailyAttendance.organization_id == organization_id,
            DailyAttendance.worker_id == data.worker_id,
            DailyAttendance.work_date == work_date,
        )
    )
    att = existing.scalar_one_or_none()
    if not att:
        # Create record with clock_out
        att = DailyAttendance(
            organization_id=organization_id,
            worker_id=data.worker_id,
            work_date=work_date,
            clock_out_time=clock_out_dt,
            notes=data.notes,
            status="present",
        )
        session.add(att)
    else:
        att.clock_out_time = clock_out_dt
        if data.notes:
            att.notes = data.notes

    # Calculate working minutes
    if att.clock_in_time and att.clock_out_time:
        t_in = to_utc(att.clock_in_time, timezone.utc)  # both stored in UTC
        duration_minutes = int((clock_out_dt - t_in).total_seconds() / 60)
        att.working_minutes = max(duration_minutes, 0)


        # Check shift threshold
        shift = None
        if att.shift_id:
            shift = await session.get(WorkShift, att.shift_id)
        if not shift:
            shift = await get_default_shift(session, organization_id)

        if shift:
            # Overtime computation
            raw_ot, ot_hours = calculate_overtime(shift, local_out, att.working_minutes)
            await session.flush()
            existing_ot = await session.execute(
                select(OvertimeRecord).where(
                    OvertimeRecord.organization_id == organization_id,
                    OvertimeRecord.daily_attendance_id == att.id,
                    OvertimeRecord.compensation_type == "cash_overtime",
                    OvertimeRecord.reason.is_(None),
                )
            )
            ot_record = existing_ot.scalars().first()
            if ot_record and ot_record.status == "pending":
                ot_record.raw_extra_minutes = raw_ot
                ot_record.rounded_overtime_hours = ot_hours
            elif not ot_record and ot_hours > Decimal("0.0"):
                ot_record = OvertimeRecord(
                    organization_id=organization_id,
                    worker_id=att.worker_id,
                    daily_attendance_id=att.id,
                    work_date=work_date,
                    raw_extra_minutes=raw_ot,
                    rounded_overtime_hours=ot_hours,
                    compensation_type="cash_overtime",
                    status="pending",
                )
                session.add(ot_record)

    await session.flush()
    await session.refresh(att)
    return att



async def create_attendance_record(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: AttendanceRecordCreate,
    zone: Optional[ZoneInfo] = None,
    *,
    source: str = "manual",
) -> DailyAttendance:
    """
    Direct attendance creation enabling back-dating and historical imports. Times without a zone are
    the organization's local ones (`zone`); they are kept in UTC.
    """
    await _require_worker(session, organization_id, data.worker_id)
    zone = zone or zone_named(None)
    clock_in_utc = to_utc(data.clock_in_time, zone) if data.clock_in_time else None
    clock_out_utc = to_utc(data.clock_out_time, zone) if data.clock_out_time else None

    # Check if record already exists for worker on this date
    existing = await session.execute(
        select(DailyAttendance).where(
            DailyAttendance.organization_id == organization_id,
            DailyAttendance.worker_id == data.worker_id,
            DailyAttendance.work_date == data.work_date,
        )
    )
    att = existing.scalar_one_or_none()
    if att:
        raise ConflictError(f"Attendance record already exists for {data.work_date}")

    working_minutes = 0
    if clock_in_utc and clock_out_utc:
        working_minutes = max(int((clock_out_utc - clock_in_utc).total_seconds() / 60), 0)


    att = DailyAttendance(
        organization_id=organization_id,
        worker_id=data.worker_id,
        shift_id=data.shift_id,
        work_date=data.work_date,
        clock_in_time=clock_in_utc,
        clock_out_time=clock_out_utc,
        working_minutes=working_minutes,
        status=data.status,
        source=source,
        work_location=data.work_location,
        notes=data.notes,
    )
    session.add(att)
    await session.flush()
    await session.refresh(att)
    return att



async def list_attendance(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: Optional[uuid.UUID] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    status: Optional[str] = None,
    worker_ids=None,
) -> List[DailyAttendance]:
    """`worker_ids` (a subquery) narrows the list to the employees the caller reaches."""
    query = select(DailyAttendance).where(DailyAttendance.organization_id == organization_id)
    if worker_ids is not None:
        query = query.where(DailyAttendance.worker_id.in_(worker_ids))
    if worker_id:
        query = query.where(DailyAttendance.worker_id == worker_id)
    if start_date:
        query = query.where(DailyAttendance.work_date >= start_date)
    if end_date:
        query = query.where(DailyAttendance.work_date <= end_date)
    if status:
        query = query.where(DailyAttendance.status == status)
    query = query.order_by(desc(DailyAttendance.work_date))
    result = await session.execute(query)
    return list(result.scalars().all())


async def claim_overtime(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: OvertimeClaimCreate,
) -> OvertimeRecord:
    await _require_worker(session, organization_id, data.worker_id)
    await _require_own_attendance(session, organization_id, data.worker_id, data.daily_attendance_id)

    raw_mins = data.raw_extra_minutes or 0
    rounded_hours = data.rounded_overtime_hours or Decimal("0.0")

    if raw_mins > 0 and rounded_hours == Decimal("0.0"):
        # Auto-compute if only raw_mins given
        quarter_hours = round(raw_mins / 15.0)
        rounded_hours = Decimal(str(quarter_hours * 0.25))

    ot = OvertimeRecord(
        organization_id=organization_id,
        worker_id=data.worker_id,
        daily_attendance_id=data.daily_attendance_id,
        work_date=data.work_date,
        raw_extra_minutes=raw_mins,
        rounded_overtime_hours=rounded_hours,
        compensation_type=data.compensation_type,
        rate_multiplier=data.rate_multiplier,
        status="pending",
        project_task_id=data.project_task_id,
        reason=data.reason,
    )
    session.add(ot)
    await session.flush()
    await session.refresh(ot)
    return ot


async def get_overtime(
    session: AsyncSession, organization_id: uuid.UUID, overtime_id: uuid.UUID, lock: bool = False
) -> OvertimeRecord:
    stmt = select(OvertimeRecord).where(OvertimeRecord.id == overtime_id, OvertimeRecord.organization_id == organization_id)
    ot = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if not ot:
        raise WorkerNotFoundError("Overtime record not found")
    return ot


async def get_regularization(
    session: AsyncSession, organization_id: uuid.UUID, regularization_id: uuid.UUID, lock: bool = False
) -> AttendanceRegularization:
    stmt = select(AttendanceRegularization).where(
        AttendanceRegularization.id == regularization_id, AttendanceRegularization.organization_id == organization_id
    )
    reg = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if not reg:
        raise WorkerNotFoundError("Regularization request not found")
    return reg


async def _require_own_attendance(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, attendance_id: Optional[uuid.UUID]
) -> None:
    """An attendance row named by a request must be that worker's own."""
    if attendance_id is None:
        return
    att = await session.get(DailyAttendance, attendance_id)
    if not att or att.organization_id != organization_id or att.worker_id != worker_id:
        raise ValidationFailedError("attendance_id", "Attendance record not found for this worker")


async def approve_overtime(
    session: AsyncSession,
    organization_id: uuid.UUID,
    overtime_id: uuid.UUID,
    approver_id: uuid.UUID,
    approved: bool,
) -> OvertimeRecord:
    ot = await get_overtime(session, organization_id, overtime_id, lock=True)

    if ot.status != "pending":
        raise ConflictError(f"Overtime record is already {ot.status}")

    ot.status = "approved" if approved else "rejected"
    ot.approved_by = approver_id
    await session.flush()
    await session.refresh(ot)
    return ot


async def create_regularization(
    session: AsyncSession,
    organization_id: uuid.UUID,
    data: AttendanceRegularizationCreate,
    zone: Optional[ZoneInfo] = None,
) -> AttendanceRegularization:
    """The requested times are kept in UTC; times without a zone are the organization's local ones."""
    await _require_worker(session, organization_id, data.worker_id)
    await _require_own_attendance(session, organization_id, data.worker_id, data.attendance_id)
    zone = zone or zone_named(None)

    reg = AttendanceRegularization(
        organization_id=organization_id,
        worker_id=data.worker_id,
        attendance_id=data.attendance_id,
        work_date=data.work_date,
        requested_clock_in=to_utc(data.requested_clock_in, zone),
        requested_clock_out=to_utc(data.requested_clock_out, zone),
        reason=data.reason,
        status="pending",
    )
    session.add(reg)
    await session.flush()
    await session.refresh(reg)
    return reg


async def approve_regularization(
    session: AsyncSession,
    organization_id: uuid.UUID,
    regularization_id: uuid.UUID,
    approver_id: uuid.UUID,
    approved: bool,
    zone: Optional[ZoneInfo] = None,
) -> AttendanceRegularization:
    reg = await get_regularization(session, organization_id, regularization_id, lock=True)

    if reg.status != "pending":
        raise ConflictError(f"Regularization request is already {reg.status}")

    reg.status = "approved" if approved else "rejected"
    reg.approved_by = approver_id

    if approved:
        zone = zone or zone_named(None)
        # Update or create underlying DailyAttendance
        att = None
        if reg.attendance_id:
            att = await session.get(DailyAttendance, reg.attendance_id)
            if att and (att.organization_id != organization_id or att.worker_id != reg.worker_id):
                att = None  # never another worker's day
        if not att:
            result = await session.execute(
                select(DailyAttendance).where(
                    DailyAttendance.organization_id == organization_id,
                    DailyAttendance.worker_id == reg.worker_id,
                    DailyAttendance.work_date == reg.work_date,
                )
            )
            att = result.scalar_one_or_none()

        working_minutes = 0
        if reg.requested_clock_in and reg.requested_clock_out:
            t_in = to_utc(reg.requested_clock_in, timezone.utc)  # both kept in UTC
            t_out = to_utc(reg.requested_clock_out, timezone.utc)
            working_minutes = max(int((t_out - t_in).total_seconds() / 60), 0)

        shift = None
        if att is not None and att.shift_id is not None:
            candidate = await session.get(WorkShift, att.shift_id)
            if candidate and candidate.organization_id == organization_id:
                shift = candidate
        if shift is None:
            shift = await get_default_shift(session, organization_id)

        if reg.requested_clock_in is not None:
            local_in = local_wall_time(reg.requested_clock_in, zone).time()
            is_late, late_minutes = evaluate_lateness(reg.work_date, local_in, shift)
        else:
            is_late, late_minutes = False, 0

        if att:
            att.clock_in_time = reg.requested_clock_in
            att.clock_out_time = reg.requested_clock_out
            att.working_minutes = working_minutes
            att.is_late = is_late
            att.late_minutes = late_minutes
            att.status = "regularized"
        else:
            att = DailyAttendance(
                organization_id=organization_id,
                worker_id=reg.worker_id,
                shift_id=shift.id if shift else None,
                work_date=reg.work_date,
                clock_in_time=reg.requested_clock_in,
                clock_out_time=reg.requested_clock_out,
                working_minutes=working_minutes,
                is_late=is_late,
                late_minutes=late_minutes,
                status="regularized",
                source="manual",
            )
            session.add(att)

    await session.flush()
    await session.refresh(reg)
    return reg

