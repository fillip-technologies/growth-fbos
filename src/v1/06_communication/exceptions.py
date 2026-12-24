from typing import Any, Optional

from fastapi import HTTPException, status


class CommunicationServiceError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str, meta: Optional[dict[str, Any]] = None) -> None:
        self.code = code
        self.message = message
        self.meta = meta
        payload: dict[str, Any] = {"code": code, "message": message, "status": status_code}
        if meta is not None:
            payload["meta"] = meta
        super().__init__(status_code=status_code, detail=payload)


class AuthenticationRequiredError(CommunicationServiceError):
    """401: The request carries no bearer access token."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", "Authentication required")


class PermissionDeniedError(CommunicationServiceError):
    """403: The caller is signed in but may not do this."""

    def __init__(self, required: str, message: Optional[str] = None) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            message or f"You need the '{required}' permission to do this",
            meta={"required_permission": required},
        )


class AuthServiceUnavailableError(CommunicationServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class InboxItemNotFoundError(CommunicationServiceError):
    def __init__(self, item_id: Optional[str] = None) -> None:
        msg = f"Inbox item '{item_id}' not found" if item_id else "Inbox item not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class NotificationRuleNotFoundError(CommunicationServiceError):
    def __init__(self, rule_id: Optional[str] = None) -> None:
        msg = f"Notification rule '{rule_id}' not found" if rule_id else "Notification rule not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class WebhookSubscriptionNotFoundError(CommunicationServiceError):
    def __init__(self, sub_id: Optional[str] = None) -> None:
        msg = f"Webhook subscription '{sub_id}' not found" if sub_id else "Webhook subscription not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DuplicateRuleCodeError(CommunicationServiceError):
    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"A notification rule with code '{code}' already exists in this organization.",
            meta={"existing_code": code},
        )


class ValidationFailedError(CommunicationServiceError):
    def __init__(self, errors: Optional[list[dict[str, Any]]] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_FAILED",
            "Schema or field-level business rules failed.",
            meta={"errors": errors} if errors else None,
        )


class MailNotConfiguredError(CommunicationServiceError):
    """503: No SMTP server or sender address is set, so no email can go out."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "MAIL_NOT_CONFIGURED",
            "Email sending is not set up on this server.",
        )


class MailSendFailedError(CommunicationServiceError):
    """502: The mail server refused the message or could not be reached."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(
            status.HTTP_502_BAD_GATEWAY,
            "MAIL_SEND_FAILED",
            "The mail server did not accept the email. Nothing was sent.",
            meta={"reason": reason[:300]},
        )


class EncryptionUnavailableError(CommunicationServiceError):
    """503: Mail account passwords cannot be stored or read until FIELD_ENCRYPTION_KEY is set."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "ENCRYPTION_UNAVAILABLE",
            "Mail account passwords can't be saved or used right now. Ask an administrator to set up field encryption.",
        )


class PeopleDirectoryUnavailableError(CommunicationServiceError):
    """503: Identity could not be reached to load people or names."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PEOPLE_DIRECTORY_UNAVAILABLE",
            "The list of people can't be loaded right now. Try again shortly.",
        )


class MailAccountNotFoundError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "MAIL_ACCOUNT_NOT_FOUND", "Mail account not found")


class MailMessageNotFoundError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "MAIL_NOT_FOUND", "Email not found")


class MailAccountNameTakenError(CommunicationServiceError):
    def __init__(self, name: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "MAIL_ACCOUNT_NAME_TAKEN",
            f"A mail account with name '{name}' already exists in this organization.",
            meta={"name": name},
        )


class MailAccountPausedError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "MAIL_ACCOUNT_PAUSED",
            "This mail account is paused.",
        )


class MailAccountNotAssignedError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "MAIL_ACCOUNT_NOT_ASSIGNED",
            "You may not send from this mail account.",
        )


class MailHostNotAllowedError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "MAIL_HOST_NOT_ALLOWED",
            "The SMTP server must be a public host name or address.",
        )


class MailAccountRequiredError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "MAIL_ACCOUNT_REQUIRED",
            "No mail account is set up for this company. Ask an administrator to add one in Mail accounts and make it the default. Nothing was sent.",
        )


class NotificationEventNotFoundError(CommunicationServiceError):
    """404: The event code is not in the notification catalog."""

    def __init__(self, event_type: str) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND, "NOT_FOUND", f"Notification event '{event_type}' is not in the catalog"
        )


class NotificationSettingConflictError(CommunicationServiceError):
    """409: Another admin saved the same event's setting at the same moment."""

    def __init__(self, event_type: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONFLICT",
            f"The setting for '{event_type}' was changed at the same time. Reload and try again.",
        )


class NotificationChannelNotFoundError(CommunicationServiceError):
    def __init__(self, channel_id: Optional[str] = None) -> None:
        msg = f"Notification channel '{channel_id}' not found" if channel_id else "Notification channel not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class DuplicateChannelError(CommunicationServiceError):
    def __init__(self, channel_type: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CHANNEL",
            f"This organization already has a '{channel_type}' channel. Change that one instead.",
            meta={"channel_type": channel_type},
        )


class NotificationTemplateNotFoundError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "No custom template for this event and channel")


class AnnouncementNotFoundError(CommunicationServiceError):
    def __init__(self, announcement_id: Optional[str] = None) -> None:
        msg = f"Announcement '{announcement_id}' not found" if announcement_id else "Announcement not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class AnnouncementFileNotFoundError(CommunicationServiceError):
    def __init__(self, file_id: Optional[str] = None) -> None:
        msg = f"Announcement file '{file_id}' not found" if file_id else "Announcement file not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", msg)


class AnnouncementStateError(CommunicationServiceError):
    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "INVALID_STATE", message)


class AnnouncementFileInvalidError(CommunicationServiceError):
    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_FILE", message)


class DocumentsUnavailableError(CommunicationServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DOCUMENTS_UNAVAILABLE",
            "The file store can't be reached right now. Try again shortly.",
        )
