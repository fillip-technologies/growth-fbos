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
from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter
from models.worker import Worker
from services.identity_client import Actor
from services.notification_client import notification_client

LEAVE_SUBJECT = "people.leave_request"
LEAVE_URL = "/people/leaves"
LETTER_SUBJECT = "people.letter"
CASE_SUBJECT = "people.disciplinary_case"
CREDENTIAL_SUBJECT = "people.credential"
VERIFICATION_SUBJECT = "people.verification"
MY_LETTERS_URL = "/people/my-letters"
MY_EDUCATION_URL = "/people/my-education"
MY_DOCUMENTS_URL = "/people/my-documents"
MY_VERIFICATION_URL = "/people/my-verification"
WARNINGS_URL = "/people/warnings"


def leave_decided(actor: Actor, leave: LeaveRequest, worker: Worker, leave_type: Optional[str] = None) -> None:
    """The person the leave is for hears it was approved or rejected (nobody is told of their own decision)."""
    if leave.status not in ("approved", "rejected"):
        return  # still waiting on another step, or nothing changed
    name = f"{worker.first_name or ''} {worker.last_name or ''}".strip()
    approved = leave.status == "approved"
    if approved:
        event_type = "people.leave.approved.v1"
    else:
        event_type = "people.leave.rejected.v1"
    day_part = leave.day_part or "full_day"
    if day_part == "first_half":
        body = f"First half of {leave.start_date.isoformat()}"
    elif day_part == "second_half":
        body = f"Second half of {leave.start_date.isoformat()}"
    elif day_part == "short_leave":
        if leave.start_time and leave.end_time:
            body = f"{leave.start_time:%H:%M} to {leave.end_time:%H:%M} on {leave.start_date.isoformat()}"
        else:
            body = f"Short leave on {leave.start_date.isoformat()}"
    else:
        body = f"{leave.start_date.isoformat()} to {leave.end_date.isoformat()}"
    notification_client.notify(
        leave.organization_id,
        [],
        roles={"requester": [worker.user_id]},
        event_type=event_type,
        title=f"Your leave was {leave.status}",
        body=body,
        action_url=LEAVE_URL,
        subject_type=LEAVE_SUBJECT,
        subject_id=leave.id,
        skip_user_id=actor.user_id,
        data={
            "worker_name": name, "leave_type": leave_type or "", "from_date": leave.start_date.isoformat(),
            "to_date": leave.end_date.isoformat(), "link": LEAVE_URL,
        },
    )


def letter_issued(actor: Actor, letter: HrLetter, worker: Worker) -> None:
    """Tell the employee a letter arrived, with no type, pay or name anywhere in the notice."""
    if worker.user_id is None:
        return
    notification_client.notify(
        letter.organization_id,
        [],
        roles={"affected_user": [worker.user_id]},
        event_type="people.letter.issued.v1",
        title="You have a new letter",
        body="A new letter is available in My letters.",
        action_url=MY_LETTERS_URL,
        subject_type=LETTER_SUBJECT,
        subject_id=letter.id,
        skip_user_id=actor.user_id,
        data={"link": MY_LETTERS_URL},
    )


def discipline_reply_received(actor: Actor, case: DisciplinaryCase) -> None:
    """Tell whoever issued the notice that a reply arrived, with no name, category or text."""
    if case.notice_issued_by is None:
        return
    link = f"{WARNINGS_URL}/{case.id}"
    notification_client.notify(
        case.organization_id,
        [],
        roles={"affected_user": [case.notice_issued_by]},
        event_type="people.discipline.reply_received.v1",
        title="A reply has arrived",
        body="An employee has replied to a request for explanation.",
        action_url=link,
        subject_type=CASE_SUBJECT,
        subject_id=case.id,
        skip_user_id=actor.user_id,
        data={"link": link},
    )


def discipline_case_updated(actor: Actor, case: DisciplinaryCase, worker: Worker) -> None:
    """Tell the employee neutrally that an update is available (no action or withdrawn after notice)."""
    if worker.user_id is None:
        return
    notification_client.notify(
        case.organization_id,
        [],
        roles={"affected_user": [worker.user_id]},
        event_type="people.discipline.updated.v1",
        title="An update is available in My letters",
        body="An update is available in My letters.",
        action_url=MY_LETTERS_URL,
        subject_type=CASE_SUBJECT,
        subject_id=case.id,
        skip_user_id=actor.user_id,
        data={"link": MY_LETTERS_URL},
    )


def credential_rejected(
    actor: Actor,
    entry_kind: str,
    entry_id: uuid.UUID,
    worker: Worker,
    *,
    hr_only: bool = False,
) -> None:
    """Tell the employee neutrally that a submission was rejected, without kind, name, or reason."""
    if worker.user_id is None or hr_only:
        return
    link = MY_DOCUMENTS_URL if entry_kind == "document" else MY_EDUCATION_URL
    notification_client.notify(
        worker.organization_id,
        [],
        roles={"affected_user": [worker.user_id]},
        event_type="people.credential.rejected.v1",
        title="A document needs your attention",
        body="Please review a document you submitted.",
        action_url=link,
        subject_type=CREDENTIAL_SUBJECT,
        subject_id=entry_id,
        skip_user_id=actor.user_id,
        data={"link": link},
    )


def verification_consent_requested(actor: Actor, worker: Worker) -> None:
    """Tell the employee neutrally that verification consent is requested, with no result or detail."""
    if worker.user_id is None:
        return
    notification_client.notify(
        worker.organization_id,
        [],
        roles={"affected_user": [worker.user_id]},
        event_type="people.verification.consent_requested.v1",
        title="Background verification consent requested",
        body="Please review and respond in My verification.",
        action_url=MY_VERIFICATION_URL,
        subject_type=VERIFICATION_SUBJECT,
        subject_id=worker.id,
        skip_user_id=actor.user_id,
        data={"link": MY_VERIFICATION_URL},
    )
