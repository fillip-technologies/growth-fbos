from typing import Any, Optional
from fastapi import HTTPException, status


class DocumentsServiceError(HTTPException):
    """Base exception for all Documents service domain errors conforming to RFC 7807."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        meta: Optional[dict[str, Any]] = None,
        details: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.code = code
        self.message = message
        self.meta = meta
        self.details = details
        payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "status": status_code,
        }
        if meta is not None:
            payload["meta"] = meta
        if details is not None:
            payload["details"] = details
        super().__init__(status_code=status_code, detail=payload)


class DocumentNotFoundError(DocumentsServiceError):
    """404: Document not found or outside caller scope."""

    def __init__(self, document_id: Optional[str] = None) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted. FBOS does not reveal which.",
        )


class VersionNotFoundError(DocumentsServiceError):
    """404: Version not found."""

    def __init__(self, version_no: Optional[int] = None) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The requested document version does not exist.",
        )


class ShareNotFoundError(DocumentsServiceError):
    """404: Share link not found."""

    def __init__(self, share_id: Optional[str] = None) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The id does not exist, or exists outside every scope you are granted. FBOS does not reveal which.",
        )


class UploadNotFoundError(DocumentsServiceError):
    """404: Upload session not found."""

    def __init__(self, upload_id: Optional[str] = None) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message="The upload session was not found.",
        )


class CategoryNotFoundError(DocumentsServiceError):
    """404: Document category not found."""

    def __init__(self, category_code: Optional[str] = None) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            message=f"Document category '{category_code}' was not found.",
        )


class FileTooLargeError(DocumentsServiceError):
    """413: Exceeds the upload limit or the category limit."""

    def __init__(self, max_bytes: int = 104857600) -> None:
        mb = max_bytes / (1024 * 1024)
        limit_label = f"{int(mb)} MB" if mb >= 1 and mb.is_integer() else f"{max_bytes} bytes"
        super().__init__(
            status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
            code="FILE_TOO_LARGE",
            message=f"Exceeds {limit_label} or the category limit.",
            meta={"max_bytes": max_bytes},
        )


class MimeTypeNotAllowedError(DocumentsServiceError):
    """415: The category doesn't accept this MIME type."""

    def __init__(self, mime_type: str) -> None:
        super().__init__(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code="MIME_TYPE_NOT_ALLOWED",
            message="The category doesn't accept this MIME type.",
            meta={"mime_type": mime_type},
        )


class DocumentLockedError(DocumentsServiceError):
    """409: An approved version locks the document against new versions."""

    def __init__(self, message: str = "An approved version locks the document against new versions.") -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="DOCUMENT_LOCKED",
            message=message,
        )


class ChecksumMismatchError(DocumentsServiceError):
    """422: SHA-256 or size of the stored object differs from declared values."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="CHECKSUM_MISMATCH",
            message="SHA-256 or size of the stored object differs from the declared values.",
        )


class DocumentScanPendingError(DocumentsServiceError):
    """409: Virus scan not finished (usually under 30 seconds). Retryable."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="DOCUMENT_SCAN_PENDING",
            message="Virus scan not finished (usually under 30 seconds).",
        )


class DocumentInfectedError(DocumentsServiceError):
    """409: File failed the virus scan."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="DOCUMENT_INFECTED",
            message="Malware detected; the file is quarantined.",
        )


class ShareExpiredError(DocumentsServiceError):
    """410: Share expired, was revoked or hit its download limit."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_410_GONE,
            code="SHARE_EXPIRED",
            message="Share expired, was revoked or hit its download limit.",
        )


class UploadExpiredError(DocumentsServiceError):
    """410: Upload session expired."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_410_GONE,
            code="UPLOAD_EXPIRED",
            message="Complete was called after the 1-hour upload window.",
        )


class SharePasswordRequiredError(DocumentsServiceError):
    """401: Password-protected share without (or with a wrong) X-Share-Password."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="SHARE_PASSWORD_REQUIRED",
            message="Password-protected share without (or with a wrong) X-Share-Password.",
        )


class SubjectNotFoundError(DocumentsServiceError):
    """422: Linked business object not found or invalid."""

    def __init__(self, message: str = "subject.type is unknown, or the object does not exist or is not visible to you.") -> None:
        super().__init__(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            code="SUBJECT_NOT_FOUND",
            message=message,
        )


class RestrictedDocumentCannotBeSharedError(DocumentsServiceError):
    """422/409: Only public, internal and confidential documents can be shared; restricted ones cannot."""

    def __init__(self) -> None:
        super().__init__(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            code="DOCUMENT_RESTRICTED",
            message="Only public, internal and confidential documents can be shared; restricted ones cannot.",
        )


class PermissionDeniedError(DocumentsServiceError):
    """403: Missing permission in scope."""

    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            code="PERMISSION_DENIED",
            message="The record is visible to you but your roles in its scope don't include the required permission.",
            meta={"required_permission": required_permission},
        )


class UnauthorizedError(DocumentsServiceError):
    """401: Missing or invalid authentication token."""

    def __init__(self, message: str = "Authentication required") -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="UNAUTHORIZED",
            message=message,
        )


class PreconditionRequiredError(DocumentsServiceError):
    """428: If-Match header is required for updating versioned resource."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            code="PRECONDITION_REQUIRED",
            message="The endpoint updates a versioned record and If-Match is missing.",
        )


class PreconditionFailedError(DocumentsServiceError):
    """412: If-Match version conflict."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            code="PRECONDITION_FAILED",
            message="The resource has been modified since it was fetched.",
        )


class CategoryUnknownError(DocumentsServiceError):
    """422: The upload names a category the organization hasn't set up."""

    def __init__(self, category_code: str) -> None:
        super().__init__(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            code="CATEGORY_UNKNOWN",
            message=f"Document category '{category_code}' is not set up for this organization.",
            meta={"category_code": category_code},
        )


class CategoryCodeExistsError(DocumentsServiceError):
    """409: Another category of the organization already uses this code."""

    def __init__(self, category_code: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="CATEGORY_CODE_EXISTS",
            message=f"A document category with code '{category_code}' already exists.",
            meta={"category_code": category_code},
        )


class SubjectLockedError(DocumentsServiceError):
    """409: The record no longer accepts new documents (e.g. an accepted quotation)."""

    def __init__(self, message: str = "This record no longer accepts new documents.") -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="SUBJECT_LOCKED",
            message=message,
        )


class AuthServiceUnavailableError(DocumentsServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="AUTH_SERVICE_UNAVAILABLE",
            message="Sign-in could not be checked right now. Try again shortly.",
        )


class SubjectServiceUnavailableError(DocumentsServiceError):
    """503: The service that owns the linked record could not be reached."""

    def __init__(self, service: str) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="SUBJECT_SERVICE_UNAVAILABLE",
            message="Access to the linked record could not be checked right now. Try again shortly.",
            meta={"service": service},
        )


class StorageUnavailableError(DocumentsServiceError):
    """503: The file store refused or couldn't be reached while saving a file."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="STORAGE_UNAVAILABLE",
            message="The file could not be saved right now. Try again shortly.",
        )


class DatabaseUnavailableError(DocumentsServiceError):
    """503: The database dropped or refused the connection; a retry gets a fresh one."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="DATABASE_UNAVAILABLE",
            message="The documents could not be loaded right now. Try again shortly.",
        )


class ValidationFailedError(DocumentsServiceError):
    """422: The request is well-formed but its values don't fit together."""

    def __init__(self, message: str) -> None:
        super().__init__(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            code="VALIDATION_FAILED",
            message=message,
        )
