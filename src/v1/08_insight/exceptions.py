from typing import Any, Optional

from fastapi import HTTPException, status


class InsightServiceError(HTTPException):
    """Base exception for all insight service domain errors."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[list[dict[str, Any]]] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        payload: dict[str, Any] = {"code": code, "message": message, "status": status_code}
        if details is not None:
            payload["details"] = details
        if meta is not None:
            payload["meta"] = meta
        super().__init__(status_code=status_code, detail=payload)


# --- Authentication and permission (401, 403, 503) -----------------------------


class AuthenticationRequiredError(InsightServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "AUTHENTICATION_REQUIRED", "Bearer token required")


class AuthServiceUnavailableError(InsightServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class PermissionDeniedError(InsightServiceError):
    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


# --- Not found (404) ---------------------------------------------------------


class AuditEventNotFoundError(InsightServiceError):
    def __init__(self, event_id: Optional[str] = None) -> None:
        msg = f"Audit event '{event_id}' not found" if event_id else "Audit event not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DashboardNotFoundError(InsightServiceError):
    def __init__(self, dashboard_code: Optional[str] = None) -> None:
        msg = f"Dashboard '{dashboard_code}' not found" if dashboard_code else "Dashboard not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class MetricNotFoundError(InsightServiceError):
    def __init__(self, metric_code: Optional[str] = None) -> None:
        msg = f"Metric '{metric_code}' not found" if metric_code else "Metric not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class ReportNotFoundError(InsightServiceError):
    def __init__(self, report_code: Optional[str] = None) -> None:
        msg = f"Report '{report_code}' not found" if report_code else "Report not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DuplicateReportCodeError(InsightServiceError):
    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"A report with code '{code}' already exists in this organization.",
            meta={"code": code},
        )


class ReportRunNotFoundError(InsightServiceError):
    def __init__(self, run_id: Optional[str] = None) -> None:
        msg = f"Report run '{run_id}' not found" if run_id else "Report run not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class SubjectNotFoundError(InsightServiceError):
    """404: Requested subject type or record does not exist in this organization."""

    def __init__(self, subject_type: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", f"No such '{subject_type}' record")


class SubjectLockedError(InsightServiceError):
    """409: Report runs receive generated files from the system only, never manual uploads."""

    def __init__(self, subject_type: str, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SUBJECT_LOCKED",
            "Report runs do not accept uploaded files.",
            meta={"status": current_status},
        )


class PolicyNotFoundError(InsightServiceError):
    def __init__(self, policy_id: Optional[str] = None) -> None:
        msg = f"Policy '{policy_id}' not found" if policy_id else "Policy not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DuplicatePolicyCodeError(InsightServiceError):
    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"A policy or SOP with code '{code}' already exists in this organization.",
            meta={"code": code},
        )


class InvalidStateTransitionError(InsightServiceError):
    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "INVALID_STATE_TRANSITION", message)


class CreateNewVersionRequiredError(InsightServiceError):
    def __init__(self, message: str = "Create a new version before editing published policy or SOP text.") -> None:
        super().__init__(status.HTTP_409_CONFLICT, "CREATE_A_NEW_VERSION", message)


class NotInAudienceError(InsightServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_IN_AUDIENCE",
            "You are not in the audience for this policy or SOP.",
        )


class PeopleUnavailableError(InsightServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PEOPLE_UNAVAILABLE",
            "People directory could not be reached right now. Try again shortly.",
        )


class ComplianceNotFoundError(InsightServiceError):
    def __init__(self, entity: str, item_id: Optional[str] = None) -> None:
        msg = f"{entity} '{item_id}' not found" if item_id else f"{entity} not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DuplicateComplianceCodeError(InsightServiceError):
    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"Compliance requirement with code '{code}' already exists in this organization.",
            meta={"code": code},
        )


class AlertRuleNotFoundError(InsightServiceError):
    def __init__(self, rule_id: Optional[str] = None) -> None:
        msg = f"Alert rule '{rule_id}' not found" if rule_id else "Alert rule not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class AlertEventNotFoundError(InsightServiceError):
    def __init__(self, event_id: Optional[str] = None) -> None:
        msg = f"Alert event '{event_id}' not found" if event_id else "Alert event not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


# --- Validation (422) --------------------------------------------------------


class ValidationFailedError(InsightServiceError):
    def __init__(self, errors: Optional[list[dict[str, Any]]] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_FAILED",
            "Schema or field-level business rules failed.",
            details=errors,
        )
