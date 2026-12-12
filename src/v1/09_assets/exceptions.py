from typing import Optional
from fastapi import HTTPException, status


class AssetsServiceError(HTTPException):
    """An error with a status and code relayed from another service (e.g. identity)."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message, "status": status_code},
        )


class AuthServiceUnavailableError(AssetsServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class AuthenticationRequiredError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "AUTHENTICATION_REQUIRED", "message": "Bearer token required", "status": 401},
        )


class PermissionDeniedError(HTTPException):
    def __init__(self, permission: str) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PERMISSION_DENIED", "message": f"Action requires permission '{permission}'", "status": 403},
        )


class ValidationFailedError(HTTPException):
    def __init__(self, field: str, issue: str) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "VALIDATION_ERROR",
                "message": "One or more fields are invalid.",
                "status": 422,
                "details": [{"field": field, "issue": issue}],
            },
        )


class AssetNotFoundError(HTTPException):
    def __init__(self, asset_id: Optional[str] = None) -> None:
        message = f"Asset '{asset_id}' not found" if asset_id is not None else "Asset not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "ASSET_NOT_FOUND", "message": message, "status": 404},
        )


class AssetCategoryNotFoundError(HTTPException):
    def __init__(self, category_id: Optional[str] = None) -> None:
        message = (
            f"Asset category '{category_id}' not found"
            if category_id is not None
            else "Asset category not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "ASSET_CATEGORY_NOT_FOUND", "message": message, "status": 404},
        )


class AssetTypeNotFoundError(HTTPException):
    def __init__(self, type_id: Optional[str] = None) -> None:
        message = f"Asset type '{type_id}' not found" if type_id is not None else "Asset type not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "ASSET_TYPE_NOT_FOUND", "message": message, "status": 404},
        )


class VendorNotFoundError(HTTPException):
    def __init__(self, vendor_id: Optional[str] = None) -> None:
        message = f"Vendor '{vendor_id}' not found" if vendor_id is not None else "Vendor not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "VENDOR_NOT_FOUND", "message": message, "status": 404},
        )


class VendorAccountNotFoundError(HTTPException):
    def __init__(self, account_id: Optional[str] = None) -> None:
        message = (
            f"Vendor account '{account_id}' not found"
            if account_id is not None
            else "Vendor account not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "VENDOR_ACCOUNT_NOT_FOUND", "message": message, "status": 404},
        )


class SubscriptionNotFoundError(HTTPException):
    def __init__(self, subscription_id: Optional[str] = None) -> None:
        message = (
            f"Subscription '{subscription_id}' not found"
            if subscription_id is not None
            else "Subscription not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SUBSCRIPTION_NOT_FOUND", "message": message, "status": 404},
        )


class LicenseNotFoundError(HTTPException):
    def __init__(self, license_id: Optional[str] = None) -> None:
        message = f"License '{license_id}' not found" if license_id is not None else "License not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "LICENSE_NOT_FOUND", "message": message, "status": 404},
        )


class LicenseSeatsExhaustedError(HTTPException):
    def __init__(self, license_id: str, total_seats: int) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "LICENSE_SEATS_EXHAUSTED",
                "message": f"All {total_seats} seats for license '{license_id}' are currently allocated",
                "status": 409,
            },
        )


class CredentialNotFoundError(HTTPException):
    def __init__(self, credential_id: Optional[str] = None) -> None:
        message = (
            f"Credential '{credential_id}' not found"
            if credential_id is not None
            else "Credential not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "CREDENTIAL_NOT_FOUND", "message": message, "status": 404},
        )


class CredentialExpiredError(HTTPException):
    def __init__(self, credential_id: str) -> None:
        super().__init__(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "CREDENTIAL_EXPIRED",
                "message": f"Credential '{credential_id}' has expired and must be rotated",
                "status": 410,
            },
        )


class DashboardNotFoundError(HTTPException):
    def __init__(self, dashboard_id: Optional[str] = None) -> None:
        message = (
            f"Dashboard '{dashboard_id}' not found"
            if dashboard_id is not None
            else "Dashboard not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "DASHBOARD_NOT_FOUND", "message": message, "status": 404},
        )


class ReportDefinitionNotFoundError(HTTPException):
    def __init__(self, report_id: Optional[str] = None) -> None:
        message = (
            f"Report definition '{report_id}' not found"
            if report_id is not None
            else "Report definition not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "REPORT_DEFINITION_NOT_FOUND", "message": message, "status": 404},
        )


class ReportRunNotFoundError(HTTPException):
    def __init__(self, run_id: Optional[str] = None) -> None:
        message = f"Report run '{run_id}' not found" if run_id is not None else "Report run not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "REPORT_RUN_NOT_FOUND", "message": message, "status": 404},
        )


class DuplicateAssetTagError(HTTPException):
    def __init__(self, tag: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_ASSET_TAG",
                "message": f"Asset with tag '{tag}' already exists",
                "status": 409,
            },
        )


class DuplicateCategoryCodeError(HTTPException):
    def __init__(self, code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_CATEGORY_CODE",
                "message": f"Asset category with code '{code}' already exists",
                "status": 409,
            },
        )


class DuplicateAssetTypeCodeError(HTTPException):
    def __init__(self, code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_ASSET_TYPE_CODE",
                "message": f"Asset type with code '{code}' already exists",
                "status": 409,
            },
        )


class DuplicateVendorCodeError(HTTPException):
    def __init__(self, code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_VENDOR_CODE",
                "message": f"Vendor with code '{code}' already exists",
                "status": 409,
            },
        )


class DuplicateDashboardCodeError(HTTPException):
    def __init__(self, code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_DASHBOARD_CODE",
                "message": f"Dashboard with code '{code}' already exists",
                "status": 409,
            },
        )


class DuplicateReportCodeError(HTTPException):
    def __init__(self, code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_REPORT_CODE",
                "message": f"Report definition with code '{code}' already exists",
                "status": 409,
            },
        )


class IdempotencyConflictError(HTTPException):
    def __init__(self, key: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": f"Request with idempotency key '{key}' is currently being processed with different parameters",
                "status": 409,
            },
        )


class AssetAlreadyAssignedError(HTTPException):
    def __init__(self, current_assignee_id: Optional[str] = None) -> None:
        meta = {"current_assignee": {"id": current_assignee_id}} if current_assignee_id else {}
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "ASSET_ALREADY_ASSIGNED", "message": "Single-custodian assets can have one active assignment.", "status": 409, "meta": meta},
        )


class InvalidStateTransitionError(HTTPException):
    def __init__(self, current_status: str, action: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "INVALID_STATE_TRANSITION", "message": f"Cannot perform '{action}' from status '{current_status}'.", "status": 409, "meta": {"current_status": current_status, "allowed_actions": []}},
        )


class StepUpRequiredError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "STEP_UP_REQUIRED", "message": "Sensitive action and the session's MFA is older than 5 minutes.", "status": 403},
        )


class PreconditionRequiredError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail={"code": "PRECONDITION_REQUIRED", "message": "If-Match header with the current ETag is required.", "status": 428},
        )


class VersionConflictError(HTTPException):
    def __init__(self, current_version: int) -> None:
        super().__init__(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail={"code": "VERSION_CONFLICT", "message": f"Resource was modified. Current version: {current_version}.", "status": 412, "meta": {"current_version": current_version}},
        )


class InfraResourceNotFoundError(HTTPException):
    def __init__(self, resource_id: Optional[str] = None) -> None:
        message = f"IT infrastructure resource '{resource_id}' not found" if resource_id is not None else "IT infrastructure resource not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "INFRA_RESOURCE_NOT_FOUND", "message": message, "status": 404},
        )


class ItTicketNotFoundError(HTTPException):
    def __init__(self, ticket_id: Optional[str] = None) -> None:
        message = f"IT ticket '{ticket_id}' not found" if ticket_id is not None else "IT ticket not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "IT_TICKET_NOT_FOUND", "message": message, "status": 404},
        )


class VaultUnavailableError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "VAULT_UNAVAILABLE",
                "message": "Secrets vault encryption is not configured or unavailable.",
                "status": 503,
            },
        )


class VaultIntegrityError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "VAULT_INTEGRITY_ERROR",
                "message": "Stored secret could not be verified.",
                "status": 500,
            },
        )


class VaultLookupUnavailableError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "VAULT_LOOKUP_UNAVAILABLE",
                "message": "Required customer or project lookup is temporarily unavailable.",
                "status": 503,
            },
        )


class VaultSecretNotFoundError(HTTPException):
    def __init__(self, message: str = "Secret not found") -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "VAULT_SECRET_NOT_FOUND", "message": message, "status": 404},
        )


class VaultGrantExistsError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "VAULT_GRANT_EXISTS",
                "message": "Access has already been granted to this recipient.",
                "status": 409,
            },
        )


class VaultLastManagerError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "VAULT_LAST_MANAGER",
                "message": "Cannot remove the last manager of this secret.",
                "status": 409,
            },
        )


class VaultSelfGrantError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "VAULT_SELF_GRANT",
                "message": "Use a break-glass reveal instead",
                "status": 403,
            },
        )


class VaultInvalidScopeError(HTTPException):
    def __init__(self, message: str = "Invalid secret scope or target reference.") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "VAULT_INVALID_SCOPE", "message": message, "status": 422},
        )


class VaultClientNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VAULT_CLIENT_NOT_FOUND",
                "message": "Customer was not found in this organization.",
                "status": 422,
            },
        )


class VaultProjectNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VAULT_PROJECT_NOT_FOUND",
                "message": "Project was not found in this organization.",
                "status": 422,
            },
        )


class VaultReasonRequiredError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VAULT_REASON_REQUIRED",
                "message": "A reason of 10 to 500 characters is required for break-glass reveal.",
                "status": 422,
            },
        )


class VaultRevealLimitError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "VAULT_REVEAL_LIMIT",
                "message": "Reveal rate limit reached. Try again later.",
                "status": 429,
            },
        )
