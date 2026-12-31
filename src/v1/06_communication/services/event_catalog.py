"""
The list of every event FBOS can notify about.

Services raise an event by code (`event_type`); an organization's settings say which channels
and recipients each code uses. The catalog is the platform's default for an event nobody has
configured yet, and what the settings screen lists. It is code, not a table: a deploy adds an
event, an admin never edits the list itself.

Codes of events that already go out today keep their exact spelling, so existing producers need
no change. New events follow the same `<module>.<thing>.<what>.v1` shape.

Recipient selectors (`default_recipients`) are hints for the settings screen and for producers
deciding whom to suggest: `assignee`, `reviewer`, `watchers`, `owner`, `unit_head`,
`approvers`, `requester`, `affected_user`, `admins` (named by communication from identity, never
by a producer), `manager`, `customer`.
"""

from dataclasses import dataclass, replace
from typing import Literal, Optional

Audience = Literal["staff", "customer", "both"]

IN_APP = ("in_app",)

MODULE_LABELS: dict[str, str] = {
    "identity": "People and access",
    "security": "Account security",
    "revenue": "Sales and customers",
    "delivery": "Tasks and work",
    "management": "Meetings",
    "control": "Approvals",
    "leave": "Leave",
    "expenses": "Expenses",
    "assets": "Assets and vault",
    "people": "HR and hiring",
    "finance": "Finance",
    "announcements": "Announcements",
}


@dataclass(frozen=True)
class EventDef:
    code: str
    module: str
    label: str
    description: str
    audience: Audience = "staff"
    default_channels: tuple[str, ...] = IN_APP
    default_customer_channels: tuple[str, ...] = ()
    default_recipients: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()
    # Locked by default: users cannot opt out (until an admin unlocks it).
    locked_default: bool = False
    # The roles a producer really sends for this event, plus `admins` (named by communication from
    # identity). A setting may only list these; the settings screen offers exactly these.
    available_recipients: tuple[str, ...] = ()
    # False while no service raises the event: it is listed ("Not available yet") but cannot be set up.
    raised: bool = True
    # False while the event is raised only for staff: customer channels cannot be chosen yet.
    customer_raised: bool = True
    # Customer channels that must not be chosen because another part of FBOS already uses them.
    blocked_customer_channels: tuple[str, ...] = ()
    # Hard limit on which channels this event may ever use (staff, customer, and fallback).
    # None means any registered channel is allowed.
    allowed_channels: Optional[tuple[str, ...]] = None


_TASK_VARS = ("task_code", "task_title", "actor_name", "due_date", "task_link")
_SLA_VARS = _TASK_VARS + ("sla_kind", "consumed_pct")
_ROLE_CHANGE_VARS = ("worker_name", "to_role", "effective_date", "reason", "link")
_PERSON_VARS = ("user_name", "user_email", "actor_name")
_MEETING_VARS = ("meeting_title", "starts_at", "location", "customer_name", "actor_name", "meeting_link")
_SENT_VARS = ("customer_name", "document_number", "document_title", "document_link", "actor_name", "company_name")


def _e(code: str, module: str, label: str, description: str, **kw) -> EventDef:
    return EventDef(code=code, module=module, label=label, description=description, **kw)


CATALOG: tuple[EventDef, ...] = (
    # ── Tasks and work ─────────────────────────────────────────────────────────────
    _e("delivery.task.created.v1", "delivery", "Task created", "A new task is created.",
       default_channels=(), default_recipients=("assignee", "watchers"), variables=_TASK_VARS),
    _e("delivery.task.status_changed.v1", "delivery", "Task status changed", "Every status change, including done, cancelled and on hold, which have their own events too.",
       default_channels=(), default_recipients=("assignee", "watchers"),
       variables=_TASK_VARS + ("from_status", "to_status")),
    _e("delivery.task.started.v1", "delivery", "Task started", "Work on a task begins (in progress).",
       default_channels=(), default_recipients=("watchers",), variables=_TASK_VARS),
    _e("delivery.task.blocked.v1", "delivery", "Task blocked", "A task cannot move until something is resolved.",
       default_channels=(), default_recipients=("assignee", "watchers", "unit_head"), variables=_TASK_VARS + ("reason",)),
    _e("delivery.task.assigned.v1", "delivery", "Task assigned", "A task is given to someone.",
       default_recipients=("assignee",), variables=_TASK_VARS),
    _e("delivery.task.review_requested.v1", "delivery", "Task ready for review", "The assignee asks the reviewer to look.",
       default_recipients=("reviewer",), variables=_TASK_VARS),
    _e("delivery.task.sent_back.v1", "delivery", "Task sent back", "A reviewer returns the task with feedback.",
       default_recipients=("assignee",), variables=_TASK_VARS + ("feedback",)),
    _e("delivery.task.done.v1", "delivery", "Task done", "A task is finished.",
       default_recipients=("watchers",), variables=_TASK_VARS),
    _e("delivery.task.cancelled.v1", "delivery", "Task cancelled", "A task is cancelled.",
       default_recipients=("assignee", "watchers"), variables=_TASK_VARS + ("reason",)),
    _e("delivery.task.held.v1", "delivery", "Task put on hold", "A task is paused.",
       default_recipients=("assignee", "reviewer", "requester"), variables=_TASK_VARS + ("reason",)),
    _e("delivery.task.resumed.v1", "delivery", "Task resumed", "A held task is back in play.",
       default_recipients=("assignee", "reviewer", "requester"), variables=_TASK_VARS),
    _e("delivery.task.commented.v1", "delivery", "New comment on a task",
       "Someone comments on a task. Watchers include everyone who commented on it before.",
       default_recipients=("assignee", "reviewer", "requester", "watchers"), variables=_TASK_VARS + ("comment",)),
    _e("delivery.task.requested.v1", "delivery", "New request for a team", "A request waits unassigned in a team's queue.",
       default_recipients=("unit_head",), variables=_TASK_VARS),
    _e("delivery.task.unassigned_place.v1", "delivery", "Role vacant, task in queue",
       "Nobody holds the role chosen for a task, so it waits in the team queue.",
       default_recipients=("unit_head",), variables=_TASK_VARS),
    _e("delivery.task.sla_at_risk.v1", "delivery", "Task SLA at risk", "A task has used most of its time limit.",
       default_recipients=("assignee", "unit_head"), variables=_SLA_VARS),
    _e("delivery.task.sla_breached.v1", "delivery", "Task SLA breached", "A task passed its time limit.",
       default_recipients=("assignee", "unit_head"), variables=_SLA_VARS),
    _e("delivery.task.sla_escalated.v1", "delivery", "Task SLA escalated", "A task is far past its time limit.",
       default_recipients=("unit_head",), variables=_SLA_VARS),
    _e("delivery.handover.requested.v1", "delivery", "Handover for a team", "Work is handed to a team and waits for its answer.",
       default_recipients=("unit_head",), variables=("subject_label", "reason", "actor_name", "link")),
    # ── Sales and customers ────────────────────────────────────────────────────────
    _e("revenue.lead.assigned.v1", "revenue", "Lead assigned", "A lead is given to someone.",
       default_recipients=("owner",), variables=("lead_name", "actor_name", "lead_link")),
    _e("revenue.client.assigned.v1", "revenue", "Customer assigned", "A customer is given to an account owner.",
       default_recipients=("owner",), variables=("customer_name", "actor_name", "customer_link")),
    _e("revenue.quotation.approved.v1", "revenue", "Quotation approved", "A quotation passed approval.",
       default_recipients=("owner",), variables=("document_number", "customer_name", "document_link")),
    _e("revenue.quotation.sent_back.v1", "revenue", "Quotation sent back", "An approver returned a quotation.",
       default_recipients=("owner",), variables=("document_number", "customer_name", "feedback", "document_link")),
    _e("revenue.opportunity.won.v1", "revenue", "Deal won", "An opportunity was won.",
       default_recipients=("owner", "admins"), variables=("customer_name", "amount", "actor_name", "link")),
    _e("revenue.billing_schedule.ready_to_bill.v1", "revenue", "Ready to bill", "A billing schedule line is due.",
       default_recipients=("owner",), variables=("customer_name", "amount", "due_date", "link")),
    _e("revenue.proposal.sent.v1", "revenue", "Proposal emailed to customer",
       "Raised once a proposal has been emailed from the Send email window, which sends the email itself with its files. "
       "Switch on a customer channel (WhatsApp, SMS) to also tell the customer there; write its words in Edit the message. "
       "Do not switch on Email here: the customer would get two.",
       audience="both", default_channels=(), default_customer_channels=(),
       default_recipients=("owner", "customer"), variables=_SENT_VARS),
    _e("revenue.quotation.sent.v1", "revenue", "Quotation emailed to customer",
       "Raised once a quotation has been emailed from the Send email window, which sends the email itself with its files. "
       "Switch on a customer channel (WhatsApp, SMS) to also tell the customer there; write its words in Edit the message. "
       "Do not switch on Email here: the customer would get two.",
       audience="both", default_channels=(), default_customer_channels=(),
       default_recipients=("owner", "customer"), variables=_SENT_VARS),
    _e("revenue.contract.sent.v1", "revenue", "Contract emailed to customer",
       "Raised once a contract has been emailed from the Send email window, which sends the email itself with its files. "
       "Switch on a customer channel (WhatsApp, SMS) to also tell the customer there; write its words in Edit the message. "
       "Do not switch on Email here: the customer would get two.",
       audience="both", default_channels=(), default_customer_channels=(),
       default_recipients=("owner", "customer"), variables=_SENT_VARS),
    # ── Meetings (management) ──────────────────────────────────────────────────────
    _e("management.meeting.scheduled.v1", "management", "Meeting scheduled", "A meeting is set.",
       audience="both", default_customer_channels=("email",), default_recipients=("affected_user", "customer"),
       variables=_MEETING_VARS),
    _e("management.meeting.updated.v1", "management", "Meeting changed", "A meeting's time or place changed.",
       audience="both", default_customer_channels=("email",), default_recipients=("affected_user", "customer"),
       variables=_MEETING_VARS),
    _e("management.meeting.cancelled.v1", "management", "Meeting cancelled", "A meeting was cancelled.",
       audience="both", default_customer_channels=("email",), default_recipients=("affected_user", "customer"),
       variables=_MEETING_VARS + ("reason",)),
    _e("management.meeting.minutes_submitted.v1", "management", "Minutes submitted", "Minutes wait for the chair's review.",
       default_recipients=("owner",), variables=("meeting_title", "actor_name", "meeting_link")),
    _e("management.meeting.minutes_approved.v1", "management", "Minutes approved", "The chair approved the minutes.",
       default_recipients=("affected_user",), variables=("meeting_title", "actor_name", "meeting_link")),
    _e("management.meeting.minutes_sent_back.v1", "management", "Minutes sent back", "The chair returned the minutes.",
       default_recipients=("assignee",), variables=("meeting_title", "note", "actor_name", "meeting_link")),
    # ── Approvals ──────────────────────────────────────────────────────────────────
    _e("approval.waiting", "control", "Waiting for your approval", "A request needs a decision.",
       default_recipients=("approvers",), variables=("request_title", "reason", "requester_name", "link"),
       locked_default=True),
    # ── Assets and vault ───────────────────────────────────────────────────────────
    _e("assets.vault.break_glass_reveal", "assets", "Vault secret revealed (break-glass)",
       "Someone revealed a secret without a direct grant.",
       default_recipients=("owner",), variables=("secret_name", "actor_name", "reason", "link"), locked_default=True),
    _e("assets.vault.sharing_changed", "assets", "Vault sharing changed", "Access to a secret was granted or removed.",
       default_recipients=("owner", "affected_user"), variables=("secret_name", "actor_name", "link"), locked_default=True),
    # ── HR and hiring ──────────────────────────────────────────────────────────────
    _e("people.interview.assigned.v1", "people", "Interview assigned", "An interviewer is picked for a candidate.",
       default_recipients=("assignee",), variables=("candidate_name", "starts_at", "actor_name", "link")),
    _e("people.interview.feedback.v1", "people", "Interview feedback in", "Feedback was submitted for a candidate.",
       default_recipients=("owner",), variables=("candidate_name", "actor_name", "link")),
    _e("people.role_change.waiting.v1", "people", "Role change waiting for approval", "A role change needs approvers.",
       default_recipients=("approvers",), variables=_ROLE_CHANGE_VARS, locked_default=True),
    _e("people.role_change.escalated.v1", "people", "Role change escalated", "An approval waited too long.",
       default_recipients=("requester", "approvers"), variables=_ROLE_CHANGE_VARS, locked_default=True),
    _e("people.role_change.rejected.v1", "people", "Role change rejected", "A role change was turned down.",
       default_recipients=("requester",), variables=_ROLE_CHANGE_VARS),
    _e("people.role_change.approved.v1", "people", "Role change approved", "A role change was approved.",
       default_recipients=("requester",), variables=_ROLE_CHANGE_VARS),
    _e("people.role_change.applied.v1", "people", "Role change applied", "A role change took effect.",
       default_recipients=("affected_user", "requester"), variables=_ROLE_CHANGE_VARS),
    _e("people.role_change.manager.v1", "people", "Report's role changed", "A role change affects a manager's report.",
       default_recipients=("manager",), variables=_ROLE_CHANGE_VARS),
    # ── People and access (identity) ───────────────────────────────────────────────
    _e("identity.user.invited.v1", "identity", "User invited", "A new user was invited to the organization.",
       default_channels=(), default_recipients=("admins",), variables=_PERSON_VARS),
    _e("identity.user.deactivated.v1", "identity", "User deactivated", "A user was switched off.",
       default_channels=(), default_recipients=("admins",), variables=_PERSON_VARS),
    _e("identity.user.permissions_changed.v1", "identity", "User's permissions changed",
       "Someone's own permissions were edited.",
       default_channels=(), default_recipients=("affected_user", "admins"),
       variables=_PERSON_VARS + ("added", "removed", "reason"), locked_default=True),
    _e("identity.role.created.v1", "identity", "Role created", "A new role was created.",
       default_channels=(), default_recipients=("admins",), variables=("role_name", "actor_name")),
    _e("identity.role.permissions_changed.v1", "identity", "Role's permissions changed", "A role's permissions were edited.",
       default_channels=(), default_recipients=("admins",), variables=("role_name", "added", "removed", "actor_name"),
       locked_default=True),
    _e("identity.role.granted.v1", "identity", "Role given to a user", "A role was given to a user.",
       default_channels=(), default_recipients=("affected_user", "admins"),
       variables=_PERSON_VARS + ("role_name",), locked_default=True),
    _e("identity.role.revoked.v1", "identity", "Role taken from a user", "A role was taken from a user.",
       default_channels=(), default_recipients=("affected_user", "admins"),
       variables=_PERSON_VARS + ("role_name", "reason"), locked_default=True),
    # ── Account security (identity) ────────────────────────────────────────────────
    _e("identity.password.changed.v1", "security", "Password changed", "A user's password was changed.",
       default_channels=(), default_recipients=("affected_user",), variables=_PERSON_VARS, locked_default=True),
    _e("identity.session.revoked.v1", "security", "Session signed out", "A sign-in session was ended.",
       default_channels=(), default_recipients=("affected_user",), variables=_PERSON_VARS + ("reason",), locked_default=True),
    _e("identity.session.login_failed.v1", "security", "Failed sign-in", "A sign-in attempt failed.",
       default_channels=(), default_recipients=("affected_user", "admins"),
       variables=_PERSON_VARS + ("reason", "ip_address"), locked_default=True),
    _e("identity.mfa.reset.v1", "security", "Two-step sign-in reset", "An admin reset a user's two-step sign-in.",
       default_channels=(), default_recipients=("affected_user", "admins"), variables=_PERSON_VARS, locked_default=True),
    # ── Leave, attendance, expenses, assets ────────────────────────────────────────
    _e("people.leave.approved.v1", "leave", "Leave approved", "A leave request was approved.",
       default_channels=(), default_recipients=("requester",), variables=("worker_name", "leave_type", "from_date", "to_date", "link")),
    _e("people.leave.rejected.v1", "leave", "Leave rejected", "A leave request was rejected.",
       default_channels=(), default_recipients=("requester",),
       variables=("worker_name", "leave_type", "from_date", "to_date", "reason", "link")),
    _e("finance.expense.approved.v1", "expenses", "Expense approved", "An expense claim was approved.",
       default_channels=(), default_recipients=("requester",), variables=("claimant_name", "amount", "category", "link")),
    _e("finance.expense.rejected.v1", "expenses", "Expense rejected", "An expense claim was rejected.",
       default_channels=(), default_recipients=("requester",), variables=("claimant_name", "amount", "category", "reason", "link")),
    _e("assets.asset.assigned.v1", "assets", "Asset assigned", "An asset is handed to someone.",
       default_channels=(), default_recipients=("affected_user",), variables=("asset_name", "asset_code", "actor_name", "link")),
    _e("assets.asset.returned.v1", "assets", "Asset returned", "An asset came back from someone.",
       default_channels=(), default_recipients=("admins",), variables=("asset_name", "asset_code", "actor_name", "link")),
    _e("assets.maintenance.scheduled.v1", "assets", "Maintenance scheduled", "Maintenance is booked for an asset.",
       default_channels=(), default_recipients=("admins",), variables=("asset_name", "asset_code", "due_date", "link")),
    # The letter itself is never described: it may be about pay.
    _e("people.letter.issued.v1", "people", "Letter issued", "HR sent an employee a letter.",
       default_recipients=("affected_user",), variables=("link",)),
    # Discipline notices stay neutral: no employee name, category, decision or text.
    _e("people.discipline.reply_received.v1", "people", "Disciplinary reply received",
       "An employee replied to a request for explanation.",
       default_recipients=("affected_user",), variables=("link",)),
    _e("people.discipline.updated.v1", "people", "Disciplinary case updated",
       "An update is available on a disciplinary case.",
       default_recipients=("affected_user",), variables=("link",)),
    # Neutral rejection notice: no document kind, name, or rejection reason.
    _e("people.credential.rejected.v1", "people", "Document needs attention",
       "HR rejected a document an employee submitted.",
       default_recipients=("affected_user",), variables=("link",)),
    # Neutral verification consent request: no result, status or check detail.
    _e("people.verification.consent_requested.v1", "people", "Verification consent requested",
       "HR asked an employee to review and give background verification consent.",
       default_channels=IN_APP, default_recipients=("affected_user",), variables=("link",)),
    # ── Finance ────────────────────────────────────────────────────────────────────
    _e("finance.subscription.renewal_due.v1", "finance", "Renewal due", "A customer's subscription nears its renewal date.",
       default_recipients=("owner",), variables=("customer_name", "service_name", "renewal_date", "link")),
    _e("finance.invoice.issued.v1", "finance", "Invoice issued", "An invoice was issued.",
       audience="both", default_channels=(), default_customer_channels=("email",), default_recipients=("owner", "customer"),
       variables=("customer_name", "invoice_number", "amount", "due_date", "invoice_link")),
    _e("finance.invoice.overdue.v1", "finance", "Invoice overdue", "An invoice passed its due date.",
       audience="both", default_channels=(), default_customer_channels=("email",), default_recipients=("owner", "customer"),
       variables=("customer_name", "invoice_number", "amount", "due_date", "invoice_link")),
    _e("finance.payment.received.v1", "finance", "Payment received", "A payment was recorded.",
       audience="both", default_channels=(), default_customer_channels=("email",), default_recipients=("owner", "customer"),
       variables=("customer_name", "invoice_number", "amount", "invoice_link")),
    # ── Announcements ──────────────────────────────────────────────────────────────
    _e("communication.announcement.published.v1", "announcements", "Announcement published",
       "A company announcement was published. In-app only.",
       default_channels=IN_APP, default_recipients=("affected_user",),
       variables=("announcement_title", "announcement_label", "link"),
       locked_default=True, allowed_channels=IN_APP),
    _e("communication.announcement.reminder.v1", "announcements", "Announcement reminder",
       "A reminder for a company announcement. In-app only.",
       default_channels=IN_APP, default_recipients=("affected_user",),
       variables=("announcement_title", "announcement_label", "link"),
       locked_default=True, allowed_channels=IN_APP),
)

# Roles a producer sends beyond the event's own defaults, by event code. Everything else offers its
# defaults. `tests/test_event_catalog.py` checks this against what each producer file sends.
_TASK_ROLES = ("assignee", "reviewer", "requester", "watchers", "unit_head")
_EXTRA_ROLES: dict[str, tuple[str, ...]] = {
    **{f"delivery.task.{name}.v1": _TASK_ROLES for name in (
        "created", "status_changed", "started", "blocked", "assigned", "review_requested", "sent_back",
        "done", "cancelled", "held", "resumed", "commented")},
    **{f"delivery.task.sla_{level}.v1": ("assignee", "reviewer", "requester", "unit_head")
       for level in ("at_risk", "breached", "escalated")},
    "assets.maintenance.scheduled.v1": ("affected_user",),
    "identity.user.invited.v1": ("affected_user",),
    "identity.user.deactivated.v1": ("affected_user",),
}


_NOT_RAISED = frozenset({"finance.invoice.issued.v1", "finance.invoice.overdue.v1", "finance.payment.received.v1"})
_NO_CUSTOMER_YET = frozenset({"management.meeting.scheduled.v1", "management.meeting.updated.v1", "management.meeting.cancelled.v1"})
# The Send email window emails the customer itself, with its files.
_EMAIL_SENT_ELSEWHERE = frozenset({"revenue.proposal.sent.v1", "revenue.quotation.sent.v1", "revenue.contract.sent.v1"})


def _with_flags(event: EventDef) -> EventDef:
    if event.code in _NOT_RAISED:
        return replace(event, raised=False, customer_raised=False, default_customer_channels=())
    if event.code in _NO_CUSTOMER_YET:
        return replace(event, customer_raised=False, default_customer_channels=())
    if event.code in _EMAIL_SENT_ELSEWHERE:
        return replace(event, blocked_customer_channels=("email",))
    return event


def _with_available(event: EventDef) -> EventDef:
    roles = [r for r in (*event.default_recipients, *_EXTRA_ROLES.get(event.code, ())) if r != "customer"]
    return replace(event, available_recipients=tuple(dict.fromkeys([*roles, "admins"])))


CATALOG = tuple(_with_flags(_with_available(event)) for event in CATALOG)

_BY_CODE: dict[str, EventDef] = {event.code: event for event in CATALOG}


def get_event(code: str) -> EventDef | None:
    return _BY_CODE.get(code)


def catalog_codes() -> frozenset[str]:
    return frozenset(_BY_CODE)


def grouped_catalog() -> list[dict]:
    """The catalog as the UI wants it: modules in display order, each with its events."""
    order = list(MODULE_LABELS)
    groups: dict[str, list[EventDef]] = {}
    for event in CATALOG:
        groups.setdefault(event.module, []).append(event)
    return [
        {"module": module, "label": MODULE_LABELS.get(module, module.title()), "events": groups[module]}
        for module in sorted(groups, key=lambda m: order.index(m) if m in order else len(order))
    ]
