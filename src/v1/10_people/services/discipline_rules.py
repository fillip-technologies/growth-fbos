"""Pure constants and rules for disciplinary cases, shared between cases and the letters engine."""

import calendar
from datetime import date
import uuid

from exceptions import ValidationFailedError

CASE_SOURCE = "disciplinary_case"

CATEGORIES = (
    "attendance",
    "misconduct",
    "performance",
    "policy_breach",
    "safety",
    "other",
)

CATEGORY_LABELS: dict[str, str] = {
    "attendance": "Attendance",
    "misconduct": "Misconduct",
    "performance": "Performance",
    "policy_breach": "Policy breach",
    "safety": "Safety",
    "other": "Other",
}

WARNING_DECISIONS = ("verbal_warning", "written_warning", "final_warning")
DECISIONS = ("no_action", *WARNING_DECISIONS)

DECISION_LABELS: dict[str, str] = {
    "no_action": "No action",
    "verbal_warning": "Verbal warning",
    "written_warning": "Written warning",
    "final_warning": "Final warning",
}

CASE_STATUSES = ("reported", "awaiting_reply", "replied", "decided", "withdrawn")


def notice_key(case_id: uuid.UUID) -> str:
    return f"{CASE_SOURCE}:{case_id}:notice"


def warning_key(case_id: uuid.UUID) -> str:
    return f"{CASE_SOURCE}:{case_id}:warning"


def add_calendar_months(start: date, months: int) -> date:
    """Add calendar months, clamping to the last day of the target month when needed."""
    total_months = (start.month - 1) + months
    year = start.year + total_months // 12
    month = (total_months % 12) + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def format_months(months: int) -> str:
    return "1 month" if months == 1 else f"{months} months"


def reject_template_braces(value: str, field: str) -> str:
    if "{{" in value:
        raise ValidationFailedError(field, "Must not contain '{{'")
    return value


def is_warning_active(case, today: date) -> bool:
    return (
        case.status == "decided"
        and case.warning_issued_at is not None
        and case.active_until is not None
        and case.active_until >= today
    )


def is_reply_overdue(case, today: date) -> bool:
    return (
        case.status == "awaiting_reply"
        and case.reply_due_date is not None
        and today > case.reply_due_date
    )


def outcome_visible_to_employee(case) -> bool:
    """Employees see a decision only for no_action, or once the warning letter has been issued."""
    if case.status != "decided":
        return False
    return case.decision == "no_action" or case.warning_issued_at is not None


def employee_case_status(case) -> str:
    if case.status == "awaiting_reply":
        return "awaiting_reply"
    if case.status == "withdrawn":
        return "withdrawn"
    if case.status == "decided" and outcome_visible_to_employee(case):
        return "closed"
    return "under_review"
