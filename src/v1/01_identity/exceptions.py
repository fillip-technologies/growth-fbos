from typing import Any, Optional

from fastapi import HTTPException, status


class IdentityServiceError(HTTPException):
    """Base exception for all identity service domain errors."""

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
        payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "status": status_code,
        }
        if details is not None:
            payload["details"] = details
        if meta is not None:
            payload["meta"] = meta
        super().__init__(
            status_code=status_code,
            detail=payload,
        )


class InvalidCredentialsError(IdentityServiceError):
    """401: Unknown email or wrong password (deliberately indistinguishable)."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="INVALID_CREDENTIALS",
            message="Invalid email or password",
        )


class AccountLockedError(IdentityServiceError):
    """423: Five failed sign-ins within 15 minutes."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_423_LOCKED,
            code="ACCOUNT_LOCKED",
            message="Five failed sign-ins within 15 minutes",
        )


class AccountNotActiveError(IdentityServiceError):
    """403: The user is invited, suspended or deactivated."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="ACCOUNT_NOT_ACTIVE",
            message="The user is invited, suspended or deactivated",
        )


class PlatformAdminRequiredError(IdentityServiceError):
    """403: The caller is not a platform super-admin."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="PLATFORM_ADMIN_REQUIRED",
            message="Platform administrator access is required for this action",
        )


class ClientAdminRequiredError(IdentityServiceError):
    """403: The caller is not a tenant (`client_admin`) or platform admin."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="CLIENT_ADMIN_REQUIRED",
            message="Tenant administrator access is required for this action",
        )


class OrganizationAmbiguousError(IdentityServiceError):
    """409: The email exists in several organizations."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ORGANIZATION_AMBIGUOUS",
            message="The email exists in several organizations",
        )


class MfaCodeInvalidError(IdentityServiceError):
    """401: Wrong or reused TOTP code."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="MFA_CODE_INVALID",
            message="Wrong or reused TOTP code",
        )


class MfaAlreadyEnabledError(IdentityServiceError):
    """409: MFA is on; starting a new enrollment would replace the secret the user signs in with."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="MFA_ALREADY_ENABLED",
            message="Two-factor sign-in is already on for this account",
        )


class ExtraAccessNeedsEndDateError(IdentityServiceError):
    """422: The user's roles come from their job in People; access given by hand must end, within the limit."""

    def __init__(self, max_days: int, details: list[dict[str, Any]]) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="EXTRA_ACCESS_NEEDS_END_DATE",
            message=(
                "This person's roles come from their job in People: change them with a role change there. "
                f"Access given here is extra access and needs an end date within {max_days} days."
            ),
            details=details,
            meta={"max_days": max_days},
        )


class MfaNotEnabledError(IdentityServiceError):
    """404: The user has no two-factor sign-in to turn off."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="MFA_NOT_ENABLED",
            message="Two-factor sign-in is not on for this user",
        )


class MfaTokenExpiredError(IdentityServiceError):
    """401: The 5-minute mfa_token expired."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="MFA_TOKEN_EXPIRED",
            message="The 5-minute mfa_token expired",
        )


class RefreshTokenInvalidError(IdentityServiceError):
    """401: Refresh token missing, expired (30 days) or revoked."""

    def __init__(self, message: str = "Refresh token missing, expired or revoked") -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="REFRESH_TOKEN_INVALID",
            message=message,
        )


class RefreshTokenReusedError(IdentityServiceError):
    """401: An already-rotated refresh token was presented; session family revoked."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="REFRESH_TOKEN_REUSED",
            message="An already-rotated refresh token was presented; the session family has been revoked",
        )


class CsrfTokenInvalidError(IdentityServiceError):
    """403: X-CSRF-Token does not match the fbos_csrf cookie on a cookie-authenticated call."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="CSRF_TOKEN_INVALID",
            message="X-CSRF-Token does not match the fbos_csrf cookie on a cookie-authenticated call",
        )


class RateLimitExceededError(IdentityServiceError):
    """429: Too many requests for rate limit class."""

    def __init__(self, retry_after: int = 60) -> None:
        self.retry_after = retry_after
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMIT_EXCEEDED",
            message="Too many requests. Please try again later",
        )


class UserNotFoundError(IdentityServiceError):
    """404: User not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="USER_NOT_FOUND",
            message="User not found",
        )


class SessionNotFoundError(IdentityServiceError):
    """404: No active session with this id for this user."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="SESSION_NOT_FOUND",
            message="Session not found or already signed out",
        )


class UserAlreadyExistsError(IdentityServiceError):
    """409: A user with this email already exists (emails are unique across the platform)."""

    def __init__(self, existing_user_id: Optional[Any] = None) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="EMAIL_ALREADY_EXISTS",
            message="A user with this email already exists",
            meta={"existing_user_id": str(existing_user_id)} if existing_user_id else None,
        )


class PreconditionFailedError(IdentityServiceError):
    """412: If-Match ETag mismatch."""

    def __init__(self, message: str = "Resource has been modified by another request") -> None:
        super().__init__(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            code="PRECONDITION_FAILED",
            message=message,
        )


class PreconditionRequiredError(IdentityServiceError):
    """428: If-Match header is required for updates."""

    def __init__(self, message: str = "If-Match header is required") -> None:
        super().__init__(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            code="PRECONDITION_REQUIRED",
            message=message,
        )


class DuplicateCodeError(IdentityServiceError):
    """409: A record with the same code exists in this organization."""

    def __init__(self, code_val: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="DUPLICATE_CODE",
            message=f"A record with code '{code_val}' already exists in this organization",
        )


class OrgUnitNotFoundError(IdentityServiceError):
    """404: Org unit not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class OrgUnitHierarchyInvalidError(IdentityServiceError):
    """422: Org unit hierarchy is invalid."""

    def __init__(self, allowed_parent_types: list[str], message: str = "This unit type can't be placed there") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="ORG_UNIT_HIERARCHY_INVALID",
            message=message,
            meta={"allowed_parent_types": allowed_parent_types},
        )


class OrgUnitCycleError(IdentityServiceError):
    """422: The new parent is inside the unit's subtree."""

    def __init__(self, message: str = "The new parent is inside the unit's subtree.") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="ORG_UNIT_CYCLE",
            message=message,
        )


class RoleIsSystemError(IdentityServiceError):
    """409: Attempt to edit a built-in system role."""

    def __init__(self, message: str = "Attempt to edit a built-in role.") -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ROLE_IS_SYSTEM",
            message=message,
        )


class RoleNotFoundError(IdentityServiceError):
    """404: Role not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class RoleAssignmentNotFoundError(IdentityServiceError):
    """404: Role assignment not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class CalendarNotFoundError(IdentityServiceError):
    """404: Calendar not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class FieldDefinitionNotFoundError(IdentityServiceError):
    """404: Field definition not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class FieldSchemaInvalidError(IdentityServiceError):
    """422: Invalid JSON Schema or removes a field in use."""

    def __init__(self, message: str = "Not valid JSON Schema 2020-12, or it removes a field still in use.") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="FIELD_SCHEMA_INVALID",
            message=message,
        )


class RecordTypeNotFoundError(IdentityServiceError):
    """404: No record type (object type) with this code is registered."""

    def __init__(self, object_type: str) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message=f"No record type '{object_type}'.",
        )


class VerticalPackNotFoundError(IdentityServiceError):
    """404: Vertical pack not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class VerticalPackInvalidError(IdentityServiceError):
    """422: Unknown references or version conflicts in manifest."""

    def __init__(self, message: str = "Unknown references or version conflicts in the manifest.") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="VERTICAL_PACK_INVALID",
            message=message,
        )


class VerticalNotFoundError(IdentityServiceError):
    """404: Vertical not found in the caller's client."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted.",
        )


class PackVersionConflictError(IdentityServiceError):
    """409: The pack version is not in a state that allows this (e.g. editing a published version)."""

    def __init__(self, message: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="PACK_VERSION_CONFLICT",
            message=message,
        )


class ResetTokenInvalidError(IdentityServiceError):
    """401: Token unknown, used or older than 30 minutes."""

    def __init__(self, message: str = "Token unknown, used or older than 30 minutes.") -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="RESET_TOKEN_INVALID",
            message=message,
        )


class InvitationInvalidError(IdentityServiceError):
    """401: Token unknown, used or older than 72 hours."""

    def __init__(self, message: str = "Token unknown, used or older than 72 hours.") -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="INVITATION_INVALID",
            message=message,
        )


class PasswordTooWeakError(IdentityServiceError):
    """422: Shorter than 12 characters or found in breached-password lists."""

    def __init__(self, message: str = "Password must be at least 12 characters long.") -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="PASSWORD_TOO_WEAK",
            message=message,
        )


class ClientCredentialsInvalidError(IdentityServiceError):
    """401: Unknown client_id, wrong secret or disabled API client."""

    def __init__(self, message: str = "Unknown client_id, wrong secret or disabled API client.") -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="CLIENT_CREDENTIALS_INVALID",
            message=message,
        )


class ClientNotFoundError(IdentityServiceError):
    """404: Tenant (`clients` table) not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="CLIENT_NOT_FOUND",
            message="Tenant not found",
        )


class ClientCodeAlreadyExistsError(IdentityServiceError):
    """409: A tenant with this code already exists."""

    def __init__(self, code_val: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="CLIENT_CODE_EXISTS",
            message=f"A tenant with code '{code_val}' already exists",
        )


class SubscriptionExpiredError(IdentityServiceError):
    """403: The tenant's service window has ended (or not started), or the tenant is not active."""

    def __init__(self, message: str = "Your organization's subscription is not active. Please contact support to renew.") -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="SUBSCRIPTION_EXPIRED",
            message=message,
        )


class InvalidSubscriptionWindowError(IdentityServiceError):
    """422: subscription_end is before subscription_start."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="INVALID_SUBSCRIPTION_WINDOW",
            message="subscription_end must be on or after subscription_start",
        )


class OrganizationNotFoundError(IdentityServiceError):
    """404: Organization not found."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ORGANIZATION_NOT_FOUND",
            message="Organization not found",
        )


class OrgCodeAlreadyExistsError(IdentityServiceError):
    """409: An organization with this code already exists."""

    def __init__(self, code_val: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ORGANIZATION_CODE_EXISTS",
            message=f"An organization with code '{code_val}' already exists",
        )


class ClientOrganizationLimitReachedError(IdentityServiceError):
    """403: Tenant has reached its maximum organization quota."""

    def __init__(self, limit: int, current: int) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="CLIENT_ORGANIZATION_LIMIT_REACHED",
            message=f"Tenant has reached the maximum allowed limit of {limit} organizations",
            meta={"limit": limit, "current": current},
        )


class OrganizationUserLimitReachedError(IdentityServiceError):
    """403: Organization has reached its maximum user quota."""

    def __init__(self, limit: int, current: int) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="ORGANIZATION_USER_LIMIT_REACHED",
            message=f"Organization has reached the maximum allowed limit of {limit} users",
            meta={"limit": limit, "current": current},
        )



class PermissionDeniedError(IdentityServiceError):
    """403: The caller is authenticated but lacks the permission for this action."""

    def __init__(self, required_permission: str, message: Optional[str] = None) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="PERMISSION_DENIED",
            message=message or f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


class ValidationFailedError(IdentityServiceError):
    """422: Field-level business rules failed. `errors` are [{field, issue}]."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="VALIDATION_FAILED",
            message="Some fields are invalid",
            details=errors,
        )

    @classmethod
    def for_field(cls, field: str, issue: str) -> "ValidationFailedError":
        return cls([{"field": field, "issue": issue}])


class UserNotInvitedError(IdentityServiceError):
    """409: Invitations can only be (re)sent to users still in `invited` status."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="USER_NOT_INVITED",
            message=f"The user is '{current_status}'; only invited users can be sent an invitation",
            meta={"status": current_status},
        )


class RoleManagedByPeopleError(IdentityServiceError):
    """409: a role that comes from the person's post in People is changed there, with a role change."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ROLE_MANAGED_BY_PEOPLE",
            message="This role comes from the person's post in People. Change it with a role change there.",
        )


class UserManagedByPeopleError(IdentityServiceError):
    """409: linked employee profile fields (name, phone, code, home unit, manager) are managed on the employee record."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="USER_MANAGED_BY_PEOPLE",
            message="Change this on the employee's record.",
        )


class SelfModificationError(IdentityServiceError):
    """403: Users can't deactivate themselves or change their own permissions."""

    def __init__(self, action: str) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="SELF_MODIFICATION_FORBIDDEN",
            message=f"You can't {action} your own account",
        )
