"""
A role change's approval, through the control service (gap plan C4.5 and C9).

People still plans the route (services/role_change_routing.py) and keeps its steps as the record and
for the screens; control decides who may decide each step. On request, people raises a control
request whose context names each planned step's approvers under control's default role change policy
(people.role_change / role_change): the open "Approval" step goes to the role change approvers' pool,
and each later slot is named or, when People did not plan it, left empty so control skips it. So the
two lists of steps stay one to one, in the same order.

Deciding happens on people's own screen: people checks its own state, records the decision in
control, then mirrors it on its step (who decided, and for whom under a delegation) and approves or
rejects the change only when control says the request is finished.

A change requested before this (no `approval_request_id`) keeps People's own rules until it finishes,
and so do People's own delegations for it. New delegations are control delegations of role changes.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
import uuid
from zoneinfo import ZoneInfo

from exceptions import ApprovalsUnavailableError
from models.role_change import RoleChange, RoleChangeStep
from models.worker import Worker
from services.control_client import ControlClient, Delegation, DecisionOutcome
from services.identity_client import Actor

SUBJECT_TYPE = "people.role_change"
REQUEST_TYPE = "role_change"
# A role change can't be edited once requested, so its version never moves.
SUBJECT_VERSION = "1"

# Control's slots after the open step, by the context key that names their approvers (control's
# services/default_policies.py ROLE_CHANGE_SLOTS, same order).
HOME_HEAD, POST_HEAD = "home_head_user_ids", "post_head_user_ids"
SLOT_KEYS = {"hr_head": "hr_head_user_ids", "access_admin": "access_user_ids", "finance": "finance_user_ids"}
ALL_SLOT_KEYS = (HOME_HEAD, POST_HEAD, *SLOT_KEYS.values())
# How a change is named in control's inbox title.
CHANGE_NAMES = {
    "promotion": "Promotion",
    "demotion": "Demotion",
    "transfer": "Transfer",
    "correction": "Role correction",
    "salary_revision": "Salary revision",
    "add_post": "New post",
    "end_post": "End of a post",
    "make_primary": "Primary post change",
}


@dataclass(frozen=True)
class RoleChangeApprovals:
    control: ControlClient
    actor: Actor


def worker_name(worker: Worker) -> str:
    return f"{worker.first_name or ''} {worker.last_name or ''}".strip()


def slot_key(step: RoleChangeStep, worker: Worker) -> Optional[str]:
    """The control slot a planned step goes in; None for the open first step."""
    if step.kind == "department_head":
        return HOME_HEAD if step.unit_id is not None and step.unit_id == worker.unit_id else POST_HEAD
    return SLOT_KEYS.get(step.kind)


def route_context(steps: list[RoleChangeStep], worker: Worker, candidates: dict[int, list[uuid.UUID]]) -> dict[str, list[str]]:
    """
    Each slot's approvers. A step left open because everyone meant for it may not decide still names
    them (`candidates`, by step seq): control leaves them out and opens the step to the pool, rather
    than skipping a step People planned.
    """
    context: dict[str, list[str]] = {key: [] for key in ALL_SLOT_KEYS}
    for step in steps:
        key = slot_key(step, worker)
        if key is None:
            continue
        named = step.approver_user_ids or [str(u) for u in candidates.get(step.seq, [])]
        context[key] = list(dict.fromkeys(named))
    return context


async def raise_request(
    approvals: Optional[RoleChangeApprovals], change: RoleChange, worker: Worker, steps: list[RoleChangeStep],
    candidates: dict[int, list[uuid.UUID]],
) -> uuid.UUID:
    if approvals is None:
        raise ApprovalsUnavailableError()
    no_approve = sorted({str(uid) for uid in (change.requested_by, worker.user_id) if uid})
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=change.id,
        subject_version=SUBJECT_VERSION,
        request_type=REQUEST_TYPE,
        title=f"{CHANGE_NAMES.get(change.change_type, 'Role change')}: {worker_name(worker)}, from {change.effective_date.isoformat()}",
        context={
            **route_context(steps, worker, candidates),
            "worker_id": str(worker.id),
            "change_type": change.change_type,
            "unit_id": str(worker.unit_id) if worker.unit_id else None,
            "no_approve_user_ids": no_approve,
        },
    )
    return state.id


async def decide(
    approvals: Optional[RoleChangeApprovals], change: RoleChange, decision: str, comment: Optional[str]
) -> DecisionOutcome:
    if approvals is None or change.approval_request_id is None:
        raise ApprovalsUnavailableError()
    return await approvals.control.decide(
        approvals.actor, change.approval_request_id, decision=decision, subject_version=SUBJECT_VERSION, comment=comment
    )


async def withdraw(approvals: Optional[RoleChangeApprovals], change: RoleChange) -> None:
    """A cancelled change's request leaves the approvers' inboxes (no-op once control finished it)."""
    if change.approval_request_id is None:
        return
    if approvals is None:
        raise ApprovalsUnavailableError()
    await approvals.control.withdraw(change.organization_id, change.approval_request_id, "The role change was cancelled")


# --- Delegations (C9) -----------------------------------------------------------------------------


def start_of(day: date, zone: ZoneInfo) -> datetime:
    """Midnight starting the day in the organization's zone, in UTC."""
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)


def delegation_window(valid_from: date, valid_to: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """People's inclusive dates as control's period: from the first day's midnight to the midnight after the last."""
    return start_of(valid_from, zone), start_of(valid_to + timedelta(days=1), zone)


def delegation_response(delegation: Delegation, zone: ZoneInfo) -> dict:
    """A control delegation as People's screen shows it: inclusive local dates."""
    last_moment = delegation.valid_to.astimezone(zone) - timedelta(microseconds=1)
    return {
        "id": delegation.id,
        "from_user_id": delegation.from_user_id,
        "to_user_id": delegation.to_user_id,
        "valid_from": delegation.valid_from.astimezone(zone).date(),
        "valid_to": max(last_moment.date(), delegation.valid_from.astimezone(zone).date()),
        "reason": delegation.reason,
    }
