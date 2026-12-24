from typing import Optional
from fastapi import HTTPException, status


class PeopleServiceError(HTTPException):
    """An error with a status and code relayed from another service (e.g. identity)."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message, "status": status_code},
        )


class AuthServiceUnavailableError(PeopleServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class ApprovalsUnavailableError(PeopleServiceError):
    """503: Approvals (the control service) could not be reached; nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APPROVALS_UNAVAILABLE",
            "Approvals could not be reached right now, so nothing was changed. Try again shortly.",
        )


class DocumentsUnavailableError(PeopleServiceError):
    """503: the documents store could not be reached, so the file can't be fetched now."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DOCUMENTS_UNAVAILABLE",
            "Files could not be reached right now. Try again shortly.",
        )


class LetterheadUnavailableError(PeopleServiceError):
    """503: the company letterhead could not be read, so no letter is drawn without it."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "LETTERHEAD_UNAVAILABLE",
            "The company letterhead could not be loaded right now, so the letter was not made. Try again shortly.",
        )


class LetterNotFoundError(PeopleServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "LETTER_NOT_FOUND", "Letter not found")


class DisciplinaryCaseNotFoundError(PeopleServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "CASE_NOT_FOUND", "Disciplinary case not found")


class CredentialNotFoundError(PeopleServiceError):
    def __init__(self, message: str = "Record not found") -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "CREDENTIAL_NOT_FOUND", message)


class VerificationFileNotFoundError(PeopleServiceError):
    def __init__(self, message: str = "Verification file not found") -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "VERIFICATION_FILE_NOT_FOUND", message)


class UnitsUnavailableError(PeopleServiceError):
    """503: the org units could not be read, so the units under one cannot be counted."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "UNITS_UNAVAILABLE",
            "The departments could not be read right now, so the units under this one can't be counted. Try again shortly.",
        )


class ManagementUnavailableError(PeopleServiceError):
    """503: skills catalog could not be reached, so nothing was saved unchecked."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "MANAGEMENT_UNAVAILABLE",
            "Skills could not be checked right now, so nothing was saved. Try again shortly.",
        )


class PhotoNotFoundError(HTTPException):
    """404: the employee file has no usable photograph (none uploaded, or it was rejected)."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PHOTO_NOT_FOUND", "message": "No photograph is on this employee file yet.", "status": 404},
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
            status_code=422,
            detail={
                "code": "VALIDATION_ERROR",
                "message": "One or more fields are invalid.",
                "status": 422,
                "details": [{"field": field, "issue": issue}],
            },
        )


class WorkerNotFoundError(HTTPException):
    def __init__(self, worker_id: Optional[str] = None) -> None:
        message = f"Worker '{worker_id}' not found" if worker_id is not None else "Worker not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "WORKER_NOT_FOUND", "message": message, "status": 404},
        )


class PositionNotFoundError(HTTPException):
    def __init__(self, position_id: Optional[str] = None) -> None:
        message = f"Position '{position_id}' not found" if position_id is not None else "Position not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "POSITION_NOT_FOUND", "message": message, "status": 404},
        )


class RequisitionNotFoundError(HTTPException):
    def __init__(self, requisition_id: Optional[str] = None) -> None:
        message = f"Requisition '{requisition_id}' not found" if requisition_id is not None else "Requisition not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "REQUISITION_NOT_FOUND", "message": message, "status": 404},
        )


class CandidateNotFoundError(HTTPException):
    def __init__(self, candidate_id: Optional[str] = None) -> None:
        message = f"Candidate '{candidate_id}' not found" if candidate_id is not None else "Candidate not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "CANDIDATE_NOT_FOUND", "message": message, "status": 404},
        )


class ApplicationNotFoundError(HTTPException):
    def __init__(self, application_id: Optional[str] = None) -> None:
        message = f"Application '{application_id}' not found" if application_id is not None else "Application not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "APPLICATION_NOT_FOUND", "message": message, "status": 404},
        )


class OfferNotFoundError(HTTPException):
    def __init__(self, offer_id: Optional[str] = None) -> None:
        message = f"Offer '{offer_id}' not found" if offer_id is not None else "Offer not found"
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "OFFER_NOT_FOUND", "message": message, "status": 404},
        )


class ConflictError(HTTPException):
    def __init__(self, message: str, code: str = "CONFLICT") -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": code, "message": message, "status": 409},
        )


class EncryptionUnavailableError(HTTPException):
    """503: ID and bank numbers cannot be stored or read until FIELD_ENCRYPTION_KEY is set."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ENCRYPTION_UNAVAILABLE",
                "message": "ID and bank numbers cannot be saved or shown right now. Ask an administrator to set up field encryption.",
                "status": 503,
            },
        )


class WorkerDocumentNotFoundError(HTTPException):
    def __init__(self, document_type: str) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "WORKER_DOCUMENT_NOT_FOUND", "message": f"No '{document_type}' record for this employee", "status": 404},
        )


class BankAccountNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "BANK_ACCOUNT_NOT_FOUND", "message": "Bank account not found", "status": 404},
        )


class RoleChangeNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "ROLE_CHANGE_NOT_FOUND", "message": "Role change not found", "status": 404},
        )


class SelfApprovalError(HTTPException):
    def __init__(self, message: str = "A role change must be approved by someone other than the person who requested it") -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SELF_APPROVAL_FORBIDDEN",
                "message": message,
                "status": 403,
            },
        )


class PostNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "POST_NOT_FOUND", "message": "Post not found", "status": 404},
        )


class NotAnApproverError(HTTPException):
    def __init__(self, waiting_for: str) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "NOT_AN_APPROVER",
                "message": f"This role change is waiting for: {waiting_for}. You are not an approver of that step",
                "status": 403,
            },
        )


class DelegationNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "DELEGATION_NOT_FOUND", "message": "Delegation not found", "status": 404},
        )


class JobProfileNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "JOB_PROFILE_NOT_FOUND", "message": "Designation not found", "status": 404},
        )


class JobDescriptionNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "JOB_DESCRIPTION_NOT_FOUND", "message": "Job description not found", "status": 404},
        )


class JobDescriptionTemplateNotFoundError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "JOB_DESCRIPTION_TEMPLATE_NOT_FOUND", "message": "Template not found", "status": 404},
        )
