"""
Internal `leave` report rows reusing People's exact list-screen visibility helper
(`self_service_scope(actor, LEAVE_APPROVE)` and `worker_ids_in(...)` in `routes/leaves.py`).
Note: `LeaveRequest.reason` is intentionally omitted from report output.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from models import LeavePlan, LeaveRequest, Worker
from permissions import LEAVE_APPLY, LEAVE_APPROVE
from services.access_scope import self_service_scope, worker_ids_in


async def list_leave_report_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor,
    *,
    identity,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    status: Optional[str] = None,
    department: Optional[str] = None,
    leave_type: Optional[str] = None,
    after: Optional[str] = None,
    limit: int = 500,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    actor.require_permission(LEAVE_APPLY)
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to_date", "'to_date' must be on or after 'from_date'")

    worker_ids = worker_ids_in(self_service_scope(actor, LEAVE_APPROVE), org_id)

    conditions = [LeaveRequest.organization_id == org_id]
    if worker_ids is not None:
        conditions.append(LeaveRequest.worker_id.in_(worker_ids))
    if from_date is not None:
        conditions.append(LeaveRequest.end_date >= from_date)
    if to_date is not None:
        conditions.append(LeaveRequest.start_date <= to_date)
    if status and status.strip():
        conditions.append(LeaveRequest.status == status.strip())

    if department and department.strip():
        raw_dept = department.strip()
        try:
            dept_uuid = uuid.UUID(raw_dept)
        except ValueError:
            unit_query = select(Worker.unit_id).where(Worker.organization_id == org_id, Worker.unit_id.is_not(None))
            if worker_ids is not None:
                unit_query = unit_query.where(Worker.id.in_(worker_ids))
            distinct_units = [uid for uid in (await session.execute(unit_query.distinct())).scalars().all() if uid is not None]
            unit_map = await identity.org_units(org_id, distinct_units)
            needle = raw_dept.lower()
            matching_units = [
                uid for uid, unit in unit_map.items()
                if needle in unit.name.lower() or (unit.code and needle in unit.code.lower())
            ]
            conditions.append(Worker.unit_id.in_(matching_units))
        else:
            conditions.append(Worker.unit_id == dept_uuid)

    if leave_type and leave_type.strip():
        raw_lt = leave_type.strip()
        try:
            lt_uuid = uuid.UUID(raw_lt)
        except ValueError:
            needle = raw_lt.lower()
            conditions.append(
                or_(
                    func.lower(LeavePlan.name).contains(needle, autoescape=True),
                    func.lower(LeavePlan.code).contains(needle, autoescape=True),
                )
            )
        else:
            conditions.append(LeaveRequest.leave_plan_id == lt_uuid)

    if after:
        try:
            after_id = uuid.UUID(after)
        except ValueError as exc:
            raise ValidationFailedError("after", "Invalid 'after' cursor.") from exc
        conditions.append(LeaveRequest.id > after_id)

    query = (
        select(
            LeaveRequest.id,
            LeaveRequest.start_date,
            LeaveRequest.end_date,
            LeaveRequest.days_count,
            LeaveRequest.day_part,
            LeaveRequest.minutes,
            LeaveRequest.status,
            LeaveRequest.approved_by,
            LeaveRequest.created_at,
            Worker.worker_code,
            Worker.first_name,
            Worker.last_name,
            Worker.unit_id,
            LeavePlan.name.label("leave_type_name"),
        )
        .join(Worker, Worker.id == LeaveRequest.worker_id)
        .join(LeavePlan, LeavePlan.id == LeaveRequest.leave_plan_id)
        .where(*conditions)
        .order_by(LeaveRequest.id.asc())
        .limit(limit + 1)
    )
    rows_raw = (await session.execute(query)).all()
    has_more = len(rows_raw) > limit
    page_rows = rows_raw[:limit]
    next_after = str(page_rows[-1].id) if has_more and page_rows else None

    if not page_rows:
        return [], None

    unit_ids = [r.unit_id for r in page_rows if r.unit_id is not None]
    unit_map = await identity.org_units(org_id, unit_ids) if unit_ids else {}

    approver_ids = list({r.approved_by for r in page_rows if r.approved_by is not None})
    approver_names: dict[uuid.UUID, str] = {}
    if approver_ids:
        worker_rows = (
            await session.execute(
                select(Worker.user_id, Worker.first_name, Worker.last_name).where(
                    Worker.organization_id == org_id,
                    Worker.user_id.in_(approver_ids),
                )
            )
        ).all()
        for uid, fn, ln in worker_rows:
            if uid is not None:
                approver_names[uid] = f"{fn or ''} {ln or ''}".strip()
        missing = [uid for uid in approver_ids if uid not in approver_names]
        if missing:
            approver_names.update(await identity.people_names(org_id, missing))

    rows: list[dict[str, Any]] = [
        {
            "employee_code": r.worker_code,
            "employee_name": f"{r.first_name or ''} {r.last_name or ''}".strip(),
            "department_name": unit_map[r.unit_id].name if r.unit_id and r.unit_id in unit_map else None,
            "leave_type_name": r.leave_type_name,
            "start_date": r.start_date.isoformat(),
            "end_date": r.end_date.isoformat(),
            "days_count": float(round(Decimal(str(r.days_count)), 2)),
            "day_part": r.day_part,
            "minutes": r.minutes,
            "status": r.status,
            "approved_by_name": approver_names.get(r.approved_by) if r.approved_by else None,
            "requested_on": r.created_at.isoformat() if r.created_at else None,
        }
        for r in page_rows
    ]
    return rows, next_after
