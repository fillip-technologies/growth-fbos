"""Pure rules, wording constant, and validation helpers for employee background verification."""

from typing import Any, Optional

from exceptions import ValidationFailedError
from models.verification import CHECK_TYPES, FINISHED_STATUSES

CONSENT_WORDING_VERSION = "2026-12-24-v1"
CONSENT_WORDING = (
    "I agree to let my employer verify my identity, address, education, past employment, "
    "and reference details as part of my background verification. Only authorized HR staff "
    "and administrators in my organization can see the checks, notes, proof files, and results. "
    "I can withdraw this consent at any time, which stops any further checks; results already "
    "recorded remain on file with HR."
)

NOTE_REQUIRED_STATUSES = frozenset(("mismatch", "could_not_verify", "not_needed"))
NO_EDUCATION_ENTRY_STATUSES = frozenset(("not_needed", "could_not_verify"))

CHECK_LABELS: dict[str, str] = {
    "identity": "Identity",
    "address": "Address",
    "education": "Education",
    "employment": "Past employment",
    "reference": "Reference",
}

DETAILS_ALLOWED_FIELDS: dict[str, dict[str, int]] = {
    "identity": {},
    "education": {},
    "address": {"address": 500, "period": 150},
    "employment": {
        "company": 200,
        "designation": 150,
        "from": 50,
        "to": 50,
        "contact": 200,
    },
    "reference": {"name": 200, "relation": 150, "contact": 200},
}


def validate_check_type(check_type: str) -> str:
    if check_type not in CHECK_TYPES:
        raise ValidationFailedError("check_type", f"Unknown verification check type '{check_type}'")
    return check_type


def validate_details(check_type: str, details: Optional[dict[str, Any]]) -> Optional[dict[str, Optional[str]]]:
    """Validate optional per-type string fields and reject unknown keys or non-string values."""
    if details is None:
        return None
    if not isinstance(details, dict):
        raise ValidationFailedError("details", "Details must be an object")

    allowed = DETAILS_ALLOWED_FIELDS[check_type]
    if not allowed:
        if details:
            raise ValidationFailedError("details", f"No detail fields are allowed for '{check_type}' checks")
        return None

    unknown = [key for key in details if key not in allowed]
    if unknown:
        raise ValidationFailedError(
            "details", f"Unknown detail field '{unknown[0]}' for '{check_type}' check"
        )

    cleaned: dict[str, Optional[str]] = {}
    for key, value in details.items():
        if value is None:
            cleaned[key] = None
            continue
        if not isinstance(value, str):
            raise ValidationFailedError("details", f"Detail field '{key}' must be a string")
        stripped = value.strip()
        if len(stripped) > allowed[key]:
            raise ValidationFailedError(
                "details", f"Detail field '{key}' must be {allowed[key]} characters or fewer"
            )
        cleaned[key] = stripped or None
    return cleaned if any(v is not None for v in cleaned.values()) else None


def effective_education_type_status(
    entry_statuses: list[str],
    general_status: Optional[str],
) -> str:
    """
    Combine per-entry education statuses (or the general row when no live entries exist) into a
    single effective status for the `education` check type.
    """
    if not entry_statuses:
        if general_status in NO_EDUCATION_ENTRY_STATUSES:
            return general_status
        return "open"
    if any(status == "open" for status in entry_statuses):
        return "open"
    if any(status == "mismatch" for status in entry_statuses):
        return "mismatch"
    if any(status == "could_not_verify" for status in entry_statuses):
        return "could_not_verify"
    if any(status == "verified" for status in entry_statuses):
        return "verified"
    return "not_needed"


def compute_overall_result(type_statuses: dict[str, str], has_active_consent: bool) -> str:
    """
    Compute the overall verification result from the five effective per-type statuses:
    - If all five are finished: `mismatch` if any mismatch, else `incomplete` if any
      `could_not_verify`, else `verified`.
    - Otherwise: `consent_needed` if no active consent, else `in_progress`.
    """
    statuses = [type_statuses.get(check_type, "open") for check_type in CHECK_TYPES]
    if all(status in FINISHED_STATUSES for status in statuses):
        if any(status == "mismatch" for status in statuses):
            return "mismatch"
        if any(status == "could_not_verify" for status in statuses):
            return "incomplete"
        return "verified"
    if not has_active_consent:
        return "consent_needed"
    return "in_progress"


def employee_check_stage(effective_status: str, has_active_consent: bool) -> str:
    """Map an effective check status to the employee-visible stage without leaking outcomes."""
    if effective_status in FINISHED_STATUSES:
        return "finished"
    if has_active_consent:
        return "in_progress"
    return "waiting"


def verification_onboarding_status(type_statuses: dict[str, str], has_active_consent: bool) -> str:
    """Onboarding checklist status for verification when `verification_required` is enabled."""
    statuses = [type_statuses.get(check_type, "open") for check_type in CHECK_TYPES]
    if all(status in FINISHED_STATUSES for status in statuses):
        return "verified"
    if has_active_consent:
        return "uploaded"
    return "pending"
