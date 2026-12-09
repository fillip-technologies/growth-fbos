from typing import Any, Optional

from fastapi import HTTPException, status


class ControlServiceError(HTTPException):
    """Base exception for all control service domain errors."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[list[dict[str, Any]]] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = details
        self.meta = meta
        payload: dict[str, Any] = {"code": code, "message": message, "status": status_code}
        if details is not None:
            payload["details"] = details
        if meta is not None:
            payload["meta"] = meta
        super().__init__(status_code=status_code, detail=payload)


# --- Authentication and permissions (401 / 403 / 503) -------------------------


class AuthenticationRequiredError(ControlServiceError):
    """401: The request carries no bearer access token."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", "Authentication required")


class PermissionDeniedError(ControlServiceError):
    """403: The caller is signed in but lacks the permission for this action."""

    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


class AuthServiceUnavailableError(ControlServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class ApproverLookupUnavailableError(ControlServiceError):
    """503: Identity could not be asked who heads a unit or who holds a permission."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APPROVER_LOOKUP_UNAVAILABLE",
            "Approvers could not be looked up right now. Try again shortly.",
        )


# --- Not found (404) ---------------------------------------------------------


class ApprovalRequestNotFoundError(ControlServiceError):
    def __init__(self, request_id: Optional[str] = None) -> None:
        msg = f"Approval request '{request_id}' not found" if request_id else "Approval request not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class ApprovalPolicyNotFoundError(ControlServiceError):
    def __init__(self, code: Optional[str] = None) -> None:
        msg = f"Approval policy '{code}' not found" if code else "Approval policy not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DelegationNotFoundError(ControlServiceError):
    def __init__(self, delegation_id: Optional[str] = None) -> None:
        msg = f"Delegation '{delegation_id}' not found" if delegation_id else "Delegation not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class SlaInstanceNotFoundError(ControlServiceError):
    def __init__(self, instance_id: Optional[str] = None) -> None:
        msg = f"SLA instance '{instance_id}' not found" if instance_id else "SLA instance not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class SlaEscalationNotFoundError(ControlServiceError):
    def __init__(self, escalation_id: Optional[str] = None) -> None:
        msg = f"SLA escalation '{escalation_id}' not found" if escalation_id else "SLA escalation not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


# --- Conflict (409) ----------------------------------------------------------


class InvalidStateTransitionError(ControlServiceError):
    def __init__(self, from_state: str, action: str, reason: Optional[str] = None) -> None:
        msg = f"Cannot perform '{action}' from state '{from_state}'" + (f": {reason}" if reason else "")
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVALID_STATE_TRANSITION",
            msg,
            meta={"current_status": from_state, "allowed_actions": []},
        )


class DuplicateOpenRequestError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_OPEN_REQUEST",
            "Only one open approval (or draft target) per subject and type.",
        )


class AlreadyDecidedError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "ALREADY_DECIDED", "A decision from this assignee on this step already exists.")


class StepNotActiveError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "STEP_NOT_ACTIVE", "Deciding on a waiting or finished step.")


class SubjectChangedError(ControlServiceError):
    """409: The subject changed after the request was raised: the requester submits it again."""

    def __init__(self, raised_on: Optional[str], given: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SUBJECT_CHANGED",
            "This was changed after it was sent for approval. It has to be sent again.",
            meta={"request_version": raised_on, "decision_version": given},
        )


class DecideInOwningServiceError(ControlServiceError):
    """409: A request its own service raised is decided from that service's screen."""

    def __init__(self, subject_type: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DECIDE_FROM_ITS_OWN_SCREEN",
            "Approve or reject this from its own screen.",
            meta={"subject_type": subject_type},
        )


class DelegationOverlapError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "DELEGATION_OVERLAP", "Two delegations for the same user overlap in time.")


# --- Forbidden (403) ---------------------------------------------------------


class NotRequesterError(ControlServiceError):
    """403: Only whoever raised a request cancels it, unless they may manage approvals."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "NOT_REQUESTER", "Only whoever raised this request can cancel it")


class NotAnApproverError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_AN_APPROVER",
            "Caller is not a pending assignee of the active step (nor their delegate).",
        )


class NotAllowedToDecideError(ControlServiceError):
    """403: This person may not decide this request (named by the requesting service, or approved an earlier step)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_ALLOWED_TO_DECIDE",
            "You can't decide this one: someone else has to.",
        )


class SelfApprovalNotAllowedError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "SELF_APPROVAL_NOT_ALLOWED",
            "Someone else must approve a request you raised.",
        )


# --- Validation (422) --------------------------------------------------------


class NoApprovalPolicyError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "NO_APPROVAL_POLICY",
            "No active policy matches and the organization requires one.",
        )


class InvalidConditionError(ControlServiceError):
    """422: A policy condition uses an operator the engine can't run."""

    def __init__(self, operators: set[str]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "INVALID_CONDITION",
            "A condition uses operators the approval engine doesn't support.",
            meta={"operators": sorted(operators)},
        )


class SubjectNotFoundError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SUBJECT_NOT_FOUND",
            "subject.type is unknown, or the object does not exist or is not visible to you.",
        )


class CommentRequiredError(ControlServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "COMMENT_REQUIRED",
            "A comment is required for reject and request_revision decisions.",
        )


class ValidationFailedError(ControlServiceError):
    def __init__(self, errors: Optional[list[dict[str, Any]]] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_FAILED",
            "Schema or field-level business rules failed.",
            details=errors,
        )
