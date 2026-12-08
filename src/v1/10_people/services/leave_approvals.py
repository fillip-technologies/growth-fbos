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

from dataclasses import dataclass
from typing import Optional
import uuid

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


@dataclass(frozen=True)
class LeaveApprovals:
    control: ControlClient
    actor: Actor


def worker_name(worker: Worker) -> str:
    return f"{worker.first_name or ''} {worker.last_name or ''}".strip()


async def raise_request(
    session: AsyncSession, approvals: Optional[LeaveApprovals], leave: LeaveRequest, worker: Worker,
    requester_user_id: Optional[uuid.UUID],
) -> uuid.UUID:
    if approvals is None:
        raise ApprovalsUnavailableError()
    manager = await session.get(Worker, worker.manager_id) if worker.manager_id else None
    no_approve = sorted({str(uid) for uid in (worker.user_id, requester_user_id) if uid})
    days = f"{leave.days_count:g}" if hasattr(leave.days_count, "__format__") else str(leave.days_count)
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=leave.id,
        subject_version=SUBJECT_VERSION,
        request_type=REQUEST_TYPE,
        title=f"Leave: {worker_name(worker)}, {days} day{'s' if float(leave.days_count) != 1 else ''} from {leave.start_date}",
        context={
            "days": float(leave.days_count),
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
