"""
A leave request's approval, through the control service (gap plan C4.3; decisions A5-A7, A11, A12).

- Submitting raises a control request with the employee's manager (their user), their unit and the
  people who may not approve it (the employee, and whoever submitted it for them). Control's default
  policy sends it to the manager, else the unit head moving up, else the holders of people.leave.approve.
- Approving or rejecting is decided on people's own screen and recorded in control. The request (and
  the leave ledger) changes only when control says it is finished.
- Leave has no send back (A12): approve or reject.
- A request made before leave went through control gets its control request the first time someone
  decides it.
"""

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ApprovalsUnavailableError, PeopleServiceError
from models.absence import LeaveRequest
from models.worker import Worker
from services.control_client import ControlClient, DecisionOutcome
from services.identity_client import Actor

SUBJECT_TYPE = "people.leave_request"
REQUEST_TYPE = "leave"
# A leave request can't be edited once made, so its version never moves (A11 has nothing to catch).
SUBJECT_VERSION = "1"
MAX_TITLE_LENGTH = 255


@dataclass(frozen=True)
class LeaveApprovals:
    control: ControlClient
    actor: Actor


def worker_name(worker: Worker) -> str:
    return f"{worker.first_name or ''} {worker.last_name or ''}".strip()


def _format_days(days_val: Decimal) -> str:
    return f"{days_val.normalize():f}" if days_val != 0 else "0"


def _build_title(name: str, leave: LeaveRequest, month_days: Decimal, month_minutes: int) -> str:
    month_parts: list[str] = []
    if month_days > 0:
        unit = "day" if month_days == 1 else "days"
        month_parts.append(f"{_format_days(month_days)} {unit}")
    if month_minutes > 0:
        month_parts.append(f"{month_minutes} min")
    suffix = f" (this month: {', '.join(month_parts)})" if month_parts else ""

    day_part = leave.day_part or "full_day"
    if day_part == "first_half":
        tail = f", first half of {leave.start_date}{suffix}"
    elif day_part == "second_half":
        tail = f", second half of {leave.start_date}{suffix}"
    elif day_part == "short_leave":
        start_s = leave.start_time.strftime("%H:%M") if leave.start_time else "?"
        end_s = leave.end_time.strftime("%H:%M") if leave.end_time else "?"
        tail = f", {start_s} to {end_s} ({leave.minutes or 0} min) on {leave.start_date}{suffix}"
    else:
        days_dec = Decimal(str(leave.days_count))
        days_str = _format_days(days_dec)
        unit = "day" if days_dec == 1 else "days"
        tail = f", {days_str} {unit} from {leave.start_date}{suffix}"

    prefix = "Leave: "
    max_name = MAX_TITLE_LENGTH - len(prefix) - len(tail)
    if len(name) > max(max_name, 0):
        name = name[: max(max_name - 1, 0)] + "…" if max_name > 1 else name[: max(max_name, 0)]
    return f"{prefix}{name}{tail}"[:MAX_TITLE_LENGTH]


async def _month_approved_totals(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, ref_date: date
) -> tuple[Decimal, int]:
    last_day = calendar.monthrange(ref_date.year, ref_date.month)[1]
    month_start = date(ref_date.year, ref_date.month, 1)
    month_end = date(ref_date.year, ref_date.month, last_day)
    days_sum, mins_sum = (
        await session.execute(
            select(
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
            ).where(
                LeaveRequest.organization_id == organization_id,
                LeaveRequest.worker_id == worker_id,
                LeaveRequest.status == "approved",
                LeaveRequest.start_date >= month_start,
                LeaveRequest.start_date <= month_end,
            )
        )
    ).one()
    return Decimal(str(days_sum)), int(mins_sum or 0)


async def raise_request(
    session: AsyncSession, approvals: Optional[LeaveApprovals], leave: LeaveRequest, worker: Worker,
    requester_user_id: Optional[uuid.UUID],
) -> uuid.UUID:
    if approvals is None:
        raise ApprovalsUnavailableError()
    manager = await session.get(Worker, worker.manager_id) if worker.manager_id else None
    no_approve = sorted({str(uid) for uid in (worker.user_id, requester_user_id) if uid})
    month_days, month_minutes = await _month_approved_totals(
        session, leave.organization_id, worker.id, leave.start_date
    )
    title = _build_title(worker_name(worker), leave, month_days, month_minutes)
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=leave.id,
        subject_version=SUBJECT_VERSION,
        request_type=REQUEST_TYPE,
        title=title,
        context={
            "days": float(leave.days_count),
            "day_part": leave.day_part or "full_day",
            "start_time": leave.start_time.strftime("%H:%M") if leave.start_time else None,
            "end_time": leave.end_time.strftime("%H:%M") if leave.end_time else None,
            "minutes": leave.minutes,
            "start_date": leave.start_date.isoformat(),
            "end_date": leave.end_date.isoformat(),
            "worker_id": str(worker.id),
            "manager_user_id": str(manager.user_id) if manager is not None and manager.user_id else None,
            "unit_id": str(worker.unit_id) if worker.unit_id else None,
            "no_approve_user_ids": no_approve,
        },
    )
    return state.id


async def decide(
    session: AsyncSession, approvals: Optional[LeaveApprovals], leave: LeaveRequest, worker: Worker, decision: str,
    comment: Optional[str] = None,
) -> DecisionOutcome:
    """Record the decision in control; raises the request first for one made before leave went through control."""
    if approvals is None:
        raise ApprovalsUnavailableError()
    if leave.approval_request_id is not None:
        try:
            return await approvals.control.decide(
                approvals.actor, leave.approval_request_id, decision=decision, subject_version=SUBJECT_VERSION, comment=comment
            )
        except PeopleServiceError as exc:
            if exc.status_code != 404:
                raise
    leave.approval_request_id = await raise_request(session, approvals, leave, worker, None)
    return await approvals.control.decide(
        approvals.actor, leave.approval_request_id, decision=decision, subject_version=SUBJECT_VERSION, comment=comment
    )
