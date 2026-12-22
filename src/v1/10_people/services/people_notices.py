"""
What people tells staff about leave, after the change is committed (best effort).
Who hears is the organization's choice (communication's notification settings); this says what
happened and names the people it can by role.

Leave goes through control: the approver is told by control's `approval.waiting`, so nothing is sent
to approvers here (no `people.leave.requested`), or they would hear twice. The requester hears the outcome.
Imports tell nobody: whoever runs one sees the result on screen (and the timeline events are the record).
"""
from typing import Optional
import uuid

from models.absence import LeaveRequest
from models.worker import Worker
from services.identity_client import Actor
from services.notification_client import notification_client

LEAVE_SUBJECT = "people.leave_request"
LEAVE_URL = "/people/leave"


def leave_decided(actor: Actor, leave: LeaveRequest, worker: Worker, leave_type: Optional[str] = None) -> None:
    """The person the leave is for hears it was approved or rejected (nobody is told of their own decision)."""
    if leave.status not in ("approved", "rejected"):
        return  # still waiting on another step, or nothing changed
    name = f"{worker.first_name or ''} {worker.last_name or ''}".strip()
    approved = leave.status == "approved"
    notification_client.notify(
        leave.organization_id,
        [],
        roles={"requester": [worker.user_id]},
        event_type=f"people.leave.{'approved' if approved else 'rejected'}.v1",
        title=f"Your leave was {leave.status}",
        body=f"{leave.start_date.isoformat()} to {leave.end_date.isoformat()}",
        action_url=LEAVE_URL,
        subject_type=LEAVE_SUBJECT,
        subject_id=leave.id,
        skip_user_id=actor.user_id,
        data={
            "worker_name": name, "leave_type": leave_type or "", "from_date": leave.start_date.isoformat(),
            "to_date": leave.end_date.isoformat(), "link": LEAVE_URL,
        },
    )
