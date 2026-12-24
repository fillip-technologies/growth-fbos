import uuid
from typing import Any, Optional
from fastapi import HTTPException, status


class RevenueServiceError(HTTPException):
    """Base exception for all revenue service domain errors."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        meta: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.code = code
        self.message = message
        self.meta = meta
        payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "status": status_code,
        }
        if meta is not None:
            payload["meta"] = meta
        super().__init__(status_code=status_code, detail=payload, headers=headers)


class AuthenticationRequiredError(RevenueServiceError):
    """401: The request carries no bearer access token."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", "Authentication required")


class PermissionDeniedError(RevenueServiceError):
    """403: The caller is signed in but lacks the permission for this action."""

    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


class AuthServiceUnavailableError(RevenueServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class ClientNotFoundError(RevenueServiceError):
    """404: Customer (`clients` table) not found or outside the caller's scope."""

    def __init__(self, client_id: Optional[str] = None) -> None:
        message = f"Customer '{client_id}' not found" if client_id else "Customer not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CLIENT_NOT_FOUND", message)


class ContactNotFoundError(RevenueServiceError):
    """404: Customer contact not found."""

    def __init__(self, contact_id: Optional[str] = None) -> None:
        message = f"Contact '{contact_id}' not found" if contact_id else "Contact not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CONTACT_NOT_FOUND", message)


class ServiceCategoryNotFoundError(RevenueServiceError):
    """404: Service category not found."""

    def __init__(self, category_id: Optional[str] = None) -> None:
        message = f"Service category '{category_id}' not found" if category_id else "Service category not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "SERVICE_CATEGORY_NOT_FOUND", message)


class ServiceProviderNotFoundError(RevenueServiceError):
    """404: Service provider not found."""

    def __init__(self, provider_id: Optional[str] = None) -> None:
        message = f"Service provider '{provider_id}' not found" if provider_id else "Service provider not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "SERVICE_PROVIDER_NOT_FOUND", message)


class ClientServiceNotFoundError(RevenueServiceError):
    """404: Client service record not found."""

    def __init__(self, record_id: Optional[str] = None) -> None:
        message = f"Client service '{record_id}' not found" if record_id else "Client service not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CLIENT_SERVICE_NOT_FOUND", message)


class DuplicateNameError(RevenueServiceError):
    """409: A record with the same name already exists in this organization."""

    def __init__(self, name: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_NAME",
            f"A record named '{name}' already exists in this organization.",
        )


class InvalidDateRangeError(RevenueServiceError):
    """422: An end date falls before its start date."""

    def __init__(self, message: str = "end_date must be on or after start_date") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_DATE_RANGE", message)


class CurrencyMismatchError(RevenueServiceError):
    """422: A client service's cost and price are in different currencies."""

    def __init__(self, message: str = "cost and price must be in the same currency") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "CURRENCY_MISMATCH", message)


class ProviderInUseError(RevenueServiceError):
    """409: Provider still has client services attached."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROVIDER_IN_USE",
            "This provider is still used by client services and cannot be deleted.",
        )


class OfferingNotFoundError(RevenueServiceError):
    """404: Service offering not found."""

    def __init__(self, offering_id: Optional[str] = None) -> None:
        message = f"Service offering '{offering_id}' not found" if offering_id else "Service offering not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "OFFERING_NOT_FOUND", message)


class OfferingTermsInvalidError(RevenueServiceError):
    """422: An offering's selling terms don't fit together (e.g. a billing period on a one-time offering)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "OFFERING_TERMS_INVALID", message, meta={"field": field})


class LeadNotFoundError(RevenueServiceError):
    """404: Lead not found."""

    def __init__(self, lead_id: Optional[str] = None) -> None:
        message = f"Lead '{lead_id}' not found" if lead_id else "Lead not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "LEAD_NOT_FOUND", message)


class SubjectTypeUnsupportedError(RevenueServiceError):
    """422: Activities are logged on leads, opportunities and contracts only."""

    def __init__(self, subject_type: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SUBJECT_TYPE_UNSUPPORTED",
            f"Activities can't be logged on '{subject_type}'.",
            meta={"subject_type": subject_type},
        )


class OpportunityNotFoundError(RevenueServiceError):
    """404: Opportunity not found."""

    def __init__(self, opportunity_id: Optional[str] = None) -> None:
        message = f"Opportunity '{opportunity_id}' not found" if opportunity_id else "Opportunity not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "OPPORTUNITY_NOT_FOUND", message)


class GSTINInvalidError(RevenueServiceError):
    """422: GSTIN format, checksum, or state-code mismatch."""

    def __init__(self, detail_msg: str = "Wrong format, bad checksum, or state code doesn't match the address") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "GSTIN_INVALID", detail_msg)


class ClientAddressRequiredError(RevenueServiceError):
    """422: The customer has no billing address yet, and the document needs one (tax, the customer's copy)."""

    def __init__(self, client_id: uuid.UUID, client_name: str, action: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CLIENT_ADDRESS_REQUIRED",
            f"Add {client_name}'s billing address before {action}.",
            meta={"client_id": str(client_id)},
        )


class DuplicateClientError(RevenueServiceError):
    """409: Same GSTIN, PAN or email domain as an existing customer."""

    def __init__(self, existing_id: Optional[uuid.UUID] = None, field: str = "GSTIN") -> None:
        meta = {"existing_client_id": str(existing_id)} if existing_id else {}
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CLIENT",
            f"A customer with the same {field} already exists.",
            meta=meta,
        )


class DuplicateCodeError(RevenueServiceError):
    """409: A record with the same code already exists in this organization."""

    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"A record with code '{code}' already exists in this organization.",
        )


class InvalidStateTransitionError(RevenueServiceError):
    """409: The state machine does not allow this action from the current status."""

    def __init__(self, current_status: str, action: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVALID_STATE_TRANSITION",
            f"The state machine does not allow action '{action}' from current status '{current_status}'.",
        )


class InvalidIfMatchError(RevenueServiceError):
    """400: The If-Match header is not a version number."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_400_BAD_REQUEST, "INVALID_IF_MATCH", "If-Match must be the version you read, like \"3\"."
        )


class PreconditionRequiredError(RevenueServiceError):
    """428: If-Match header is required for updates."""

    def __init__(self, message: str = "If-Match header is required for updates") -> None:
        super().__init__(status.HTTP_428_PRECONDITION_REQUIRED, "PRECONDITION_REQUIRED", message)


class VersionConflictError(RevenueServiceError):
    """412: If-Match ETag is stale."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            status.HTTP_412_PRECONDITION_FAILED,
            "VERSION_CONFLICT",
            f"The resource was modified by another request. Current version is {current_version}.",
            meta={"current_version": current_version},
        )


class QuotationNotFoundError(RevenueServiceError):
    """404: Quotation revision not found."""

    def __init__(self, quotation_id: Optional[str] = None) -> None:
        message = f"Quotation '{quotation_id}' not found" if quotation_id else "Quotation not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "QUOTATION_NOT_FOUND", message)


class ContractNotFoundError(RevenueServiceError):
    """404: Contract not found."""

    def __init__(self, contract_id: Optional[str] = None) -> None:
        message = f"Contract '{contract_id}' not found" if contract_id else "Contract not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CONTRACT_NOT_FOUND", message)


class PaymentTermsTotalError(RevenueServiceError):
    """422: Payment-term percentages must total 100."""

    def __init__(self, total_percent: float) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PAYMENT_TERMS_TOTAL_INVALID",
            f"Payment-term percentages must total 100, but sum was {total_percent}%.",
        )


class OneTimeTermsNotNeededError(RevenueServiceError):
    """422: The quotation has only recurring lines, so there is no one-time value to schedule."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ONE_TIME_TERMS_NOT_NEEDED",
            "Every line of this quotation is a recurring fee, billed each period; leave out the other payment terms.",
        )


class QuotationNotAcceptedError(RevenueServiceError):
    """409: Contract can only be created from an accepted quotation."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "QUOTATION_NOT_ACCEPTED",
            f"Contract can only be created from an accepted quotation. Current status: '{current_status}'.",
        )


class QuotationHasContractError(RevenueServiceError):
    """409: The quotation already has a contract that isn't cancelled."""

    def __init__(self, contract_id: uuid.UUID, contract_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "QUOTATION_HAS_CONTRACT",
            f"This quotation already has contract {contract_no}. Correct that contract, or cancel it first.",
            meta={"contract_id": str(contract_id), "contract_no": contract_no},
        )


class ContractAlreadyBilledError(RevenueServiceError):
    """409: Something of the contract is invoiced, so it can no longer be corrected or cancelled."""

    def __init__(self, invoice_id: Optional[uuid.UUID]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_ALREADY_BILLED",
            "Part of this contract is already invoiced, so it can't be corrected or cancelled. "
            "Cancel or credit the invoice first.",
            meta={"invoice_id": str(invoice_id) if invoice_id else None},
        )


class ContractPaymentReadyError(RevenueServiceError):
    """409: A payment of the contract is ready to bill; changing its terms or dates would move it."""

    def __init__(self, line_ids: list[uuid.UUID]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_PAYMENT_READY",
            "A payment of this contract is ready to bill. Bill it, or put it back to planned, before changing "
            "the dates or payment terms.",
            meta={"line_ids": [str(line_id) for line_id in line_ids]},
        )


class ContractHasProjectError(RevenueServiceError):
    """409: A project is linked to the contract, so it can't be cancelled."""

    def __init__(self, work_unit_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_HAS_PROJECT",
            "A project is linked to this contract, so it can't be cancelled.",
            meta={"work_unit_id": str(work_unit_id)},
        )


class ContractDatesInvalidError(RevenueServiceError):
    """422: The contract would end before it starts."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CONTRACT_DATES_INVALID",
            "The contract's end date must be on or after its start date.",
        )


class QuotationFrozenError(RevenueServiceError):
    """409: Quotation revision is frozen; a new revision must be created instead."""

    def __init__(self, action: str, status_val: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "QUOTATION_FROZEN",
            f"Cannot {action} quotation in '{status_val}' status. A new revision must be created instead.",
        )


class InvoiceNotFoundError(RevenueServiceError):
    """404: Invoice or credit note not found."""

    def __init__(self, invoice_id: Optional[str] = None) -> None:
        message = f"Invoice '{invoice_id}' not found" if invoice_id else "Invoice not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "INVOICE_NOT_FOUND", message)


class NotAProformaError(RevenueServiceError):
    """409: Sending, cancelling or converting is for proforma invoices only."""

    def __init__(self, doc_type: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "NOT_A_PROFORMA", f"Only a proforma invoice can do this, not a {doc_type.replace('_', ' ')}.",
        )


class ProformaNotIssuableError(RevenueServiceError):
    """409: A proforma is not a tax document; it becomes one by being converted."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_NOT_ISSUABLE",
            "A proforma invoice isn't issued: convert it into a tax invoice and issue that.",
        )


class ProformaAlreadyConvertedError(RevenueServiceError):
    """409: The proforma was converted already; the tax invoice it became is named."""

    def __init__(self, invoice_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_ALREADY_CONVERTED",
            "This proforma invoice was already converted into a tax invoice.",
            meta={"converted_to_id": str(invoice_id)},
        )


class ProformaNotConvertibleError(RevenueServiceError):
    """409: A cancelled proforma isn't converted."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_NOT_CONVERTIBLE", f"A {current_status} proforma invoice can't be converted.",
        )


class PaymentNotFoundError(RevenueServiceError):
    """404: Payment not found."""

    def __init__(self, payment_id: Optional[str] = None) -> None:
        message = f"Payment '{payment_id}' not found" if payment_id else "Payment not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "PAYMENT_NOT_FOUND", message)


class CollectionCaseNotFoundError(RevenueServiceError):
    """404: Collection case not found."""

    def __init__(self, case_id: Optional[str] = None) -> None:
        message = f"Collection case '{case_id}' not found" if case_id else "Collection case not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "COLLECTION_CASE_NOT_FOUND", message)


class InvoiceAlreadyIssuedError(RevenueServiceError):
    """409: Invoice is already issued and immutable."""

    def __init__(self, invoice_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVOICE_ALREADY_ISSUED",
            f"Invoice '{invoice_no}' is already issued and immutable.",
        )


class InvoicePdfNotAvailableError(RevenueServiceError):
    """501: Invoice PDF generation and storage is not implemented yet."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_501_NOT_IMPLEMENTED,
            "INVOICE_PDF_NOT_AVAILABLE",
            "Invoice PDF generation is not available yet.",
        )


class InvoiceNotIssuedError(RevenueServiceError):
    """409: Action requires the invoice to be issued."""

    def __init__(self, status_val: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVOICE_NOT_ISSUED",
            f"Action requires invoice to be issued. Current status: '{status_val}'.",
        )


class InvoiceOverallocatedError(RevenueServiceError):
    """422 ALLOCATION_EXCEEDS_BALANCE: an allocation is larger than the invoice's balance due."""

    def __init__(self, balance_due: float, allocated: float) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_EXCEEDS_BALANCE",
            f"Allocation amount {allocated} exceeds invoice balance due of {balance_due}.",
        )


class AllocationClientMismatchError(RevenueServiceError):
    """422: A payment can only settle invoices of the customer who paid."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_CLIENT_MISMATCH",
            "A payment can only be allocated to invoices of the customer who made it.",
        )


class AllocationExceedsPaymentError(RevenueServiceError):
    """422 ALLOCATION_EXCEEDS_PAYMENT: sum of allocations > amount + TDS."""

    def __init__(self, available: float, allocated: float) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_EXCEEDS_PAYMENT",
            f"Allocation amount {allocated} exceeds the payment's unallocated balance of {available}.",
        )


class IdempotencyKeyRequiredError(RevenueServiceError):
    """400: Idempotency-Key header is required for this request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_400_BAD_REQUEST,
            "IDEMPOTENCY_KEY_REQUIRED",
            "The Idempotency-Key header is required for this request",
        )


class InvalidWebhookSignatureError(RevenueServiceError):
    """401: Razorpay webhook signature verification failed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_SIGNATURE",
            "Razorpay webhook signature verification failed",
        )


class SubjectNotFoundError(RevenueServiceError):
    """404: Documents asked about a record type revenue doesn't have, or one outside the org."""

    def __init__(self, subject_type: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", f"No such '{subject_type}' record")


class SubjectLockedError(RevenueServiceError):
    """409: The record is closed and no longer accepts documents."""

    def __init__(self, subject_type: str, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SUBJECT_LOCKED",
            f"A {current_status} {subject_type.split('.')[-1]} no longer accepts documents.",
            meta={"status": current_status},
        )


class DocumentsServiceUnavailableError(RevenueServiceError):
    """503: The documents service could not be reached."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DOCUMENTS_SERVICE_UNAVAILABLE",
            "Documents could not be reached right now. Try again shortly.",
        )


class DeliveryServiceUnavailableError(RevenueServiceError):
    """503: The delivery service (tasks) could not be reached."""

    def __init__(
        self,
        message: str = "Tasks could not be reached right now, so the call wasn't saved. Try again shortly, or log it without a task.",
    ) -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "DELIVERY_SERVICE_UNAVAILABLE", message)


class SignedCopyRequiredError(RevenueServiceError):
    """409: A contract can't be activated before its signed copy is attached."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SIGNED_COPY_REQUIRED",
            "Attach the signed copy of the contract before activating it.",
        )


class DocumentNotLinkedError(RevenueServiceError):
    """422: The document isn't attached to this contract (or isn't visible to the caller)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "DOCUMENT_NOT_LINKED",
            "Upload the signed copy to this contract first; that document isn't attached to it.",
        )


class MailUnavailableError(RevenueServiceError):
    """503: The communication service, which sends email, is not set up or can't be reached."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "MAIL_SERVICE_UNAVAILABLE",
            "Email can't be sent right now. Nothing was sent; try again shortly.",
        )


class QuotationNotEmailableError(RevenueServiceError):
    """409: Only an open (not yet answered) or accepted quotation goes to the customer."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "QUOTATION_NOT_EMAILABLE",
            f"A quotation that is {current_status.replace('_', ' ')} can't be emailed to the customer.",
            meta={"status": current_status},
        )


class DocumentNotAttachedError(RevenueServiceError):
    """422: A file picked for the email isn't attached to the record being emailed."""

    def __init__(self, document_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "DOCUMENT_NOT_ATTACHED",
            "One of the chosen files isn't attached here any more. Reload and choose again.",
            meta={"document_id": str(document_id)},
        )


class AttachmentsTooLargeError(RevenueServiceError):
    """422: The chosen files together are more than an email may carry."""

    def __init__(self, total_bytes: int, limit_bytes: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "ATTACHMENTS_TOO_LARGE",
            f"The chosen files come to {total_bytes / 1048576:.1f} MB; an email may carry {limit_bytes / 1048576:.0f} MB.",
            meta={"total_bytes": total_bytes, "limit_bytes": limit_bytes},
        )


class ValidityInPastError(RevenueServiceError):
    """422: A quotation can't be made valid until a day that has passed."""

    def __init__(self, valid_until: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDITY_IN_PAST",
            f"Valid until must be today or later, not {valid_until}.",
            meta={"valid_until": valid_until},
        )


class ChangeNoteRequiredError(RevenueServiceError):
    """422: Recording a change request needs what the customer asked for."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CHANGE_NOTE_REQUIRED",
            "Write down what the customer asked to change.",
        )


class ContractNotEmailableError(RevenueServiceError):
    """409: A terminated or expired contract isn't sent to the customer."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_NOT_EMAILABLE",
            f"A contract that is {current_status.replace('_', ' ')} can't be emailed to the customer.",
            meta={"status": current_status},
        )


class LeadAlreadyClaimedError(RevenueServiceError):
    """409: Someone else claimed the lead first."""

    def __init__(self, owner_user_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_ALREADY_CLAIMED",
            "Someone else has already claimed this lead.",
            meta={"owner_user_id": str(owner_user_id)},
        )


class LeadsNotAssignableError(RevenueServiceError):
    """409: Some of the leads asked for can't be assigned in bulk; none were changed."""

    def __init__(self, leads: list[dict]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEADS_NOT_ASSIGNABLE",
            f"{len(leads)} of the selected leads can no longer be assigned (taken, closed or removed). Nothing was changed.",
            meta={"leads": leads},
        )


class LeadNotClaimedError(RevenueServiceError):
    """409: The lead needs someone handling it before this can be done."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_NOT_CLAIMED",
            "Claim this lead first: it has nobody handling its sales outreach.",
        )


class NotLeadOwnerError(RevenueServiceError):
    """403: Only the person handling the lead, or someone who may assign leads, may do this."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_LEAD_OWNER",
            "Only the person handling this lead, or a sales manager, can do this.",
            meta={"required_permission": "revenue.lead.assign"},
        )


class ApprovalsUnavailableError(RevenueServiceError):
    """503: Approvals (the control service) could not be reached; nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APPROVALS_UNAVAILABLE",
            "Approvals could not be reached right now, so nothing was changed. Try again shortly.",
        )


class SendBackReasonRequiredError(RevenueServiceError):
    """422: A quotation is sent back with the reason the submitter should fix."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SEND_BACK_REASON_REQUIRED",
            "Say what should change before the quotation is sent back.",
        )


class QuotationSelfApprovalError(RevenueServiceError):
    """403: The person who submitted a quotation for approval may not approve it."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "SELF_APPROVAL_NOT_ALLOWED",
            "Someone else must approve a quotation you submitted.",
        )


class LeadAssigneeNotAllowedError(RevenueServiceError):
    """422: The person can't be given leads: inactive, or without lead write access."""

    def __init__(self, user_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "LEAD_ASSIGNEE_NOT_ALLOWED",
            "This person can't take leads: they need to be active and allowed to work leads.",
            meta={"user_id": str(user_id)},
        )


class LeadCallRequiredError(RevenueServiceError):
    """409: A lead is qualified only after a call with them was logged."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_CALL_REQUIRED",
            "Log a call with this lead before qualifying it.",
        )


class LeadDetailsFrozenError(RevenueServiceError):
    """409: A qualified or converted lead's details stay as they were; the customer's are corrected instead."""

    def __init__(self, lead_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_DETAILS_FROZEN",
            "This lead is already qualified, so its contact details can't be changed here. Correct them on its customer instead.",
            meta={"status": lead_status},
        )


class PeopleUnavailableError(RevenueServiceError):
    """503: Identity could not say who may take leads."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PEOPLE_UNAVAILABLE",
            "Who can take leads could not be checked right now. Try again shortly.",
        )


class ProposalNotFoundError(RevenueServiceError):
    """404: Proposal not found in this organization."""

    def __init__(self, proposal_id: Optional[str] = None) -> None:
        message = f"Proposal '{proposal_id}' not found" if proposal_id else "Proposal not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "PROPOSAL_NOT_FOUND", message)


class ProposalAlreadyOpenError(RevenueServiceError):
    """409: The opportunity already has a proposal being worked on; revise that one instead."""

    def __init__(self, proposal_id: uuid.UUID, proposal_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_ALREADY_OPEN",
            f"Proposal {proposal_no} is still open on this opportunity. Revise it instead of starting another.",
            meta={"proposal_id": str(proposal_id)},
        )


class ProposalFrozenError(RevenueServiceError):
    """409: Only a draft proposal changes; a sent one is revised into a new version."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_FROZEN",
            f"A proposal that is {current_status.replace('_', ' ')} can't be changed. Revise it to make a new version.",
            meta={"status": current_status},
        )


class ProposalNotEmailableError(RevenueServiceError):
    """409: A replaced or rejected proposal doesn't go to the customer."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_NOT_EMAILABLE",
            f"A proposal that is {current_status.replace('_', ' ')} can't be emailed to the customer.",
            meta={"status": current_status},
        )


class ProposalEmptyError(RevenueServiceError):
    """422: A proposal goes to the customer with something in it: a scope or a service."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROPOSAL_EMPTY",
            "Add the scope of work or at least one service before sending the proposal.",
        )


class ProposalRequiredError(RevenueServiceError):
    """409: A sale that started from a lead is quoted from its accepted proposal."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_REQUIRED",
            "This opportunity came from a lead: the customer accepts a proposal first, and the quotation is made from it.",
        )


class QuotationApprovalRequiredError(RevenueServiceError):
    """409: A discount over the limit is approved before the quotation goes to the customer."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "QUOTATION_APPROVAL_REQUIRED",
            "This quotation's discount is over 20%, so it needs approval before it goes to the customer. Send it for approval first.",
        )


class ProposalAlreadyQuotedError(RevenueServiceError):
    """409: The accepted proposal already has its quotation; work on that one."""

    def __init__(self, quotation_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_ALREADY_QUOTED",
            "A quotation was already made from this proposal.",
            meta={"quotation_id": str(quotation_id)},
        )


class ProposalHasNoServicesError(RevenueServiceError):
    """422: An accepted proposal without services has nothing to copy into a quotation."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROPOSAL_HAS_NO_SERVICES",
            "The proposal lists no services to copy. Add a quotation with its items on the opportunity instead.",
        )


class LeadImportNotFoundError(RevenueServiceError):
    """404: No such lead import in the organization."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "LEAD_IMPORT_NOT_FOUND", f"Lead import '{import_id}' not found")


class LeadImportClosedError(RevenueServiceError):
    """409: The import already ran (or failed); start a new one to import the file again."""

    def __init__(self, import_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
            meta={"status": import_status},
        )


class LeadImportTooManyRowsError(RevenueServiceError):
    """422: More rows sent than the file was said to have when the import started."""

    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "LEAD_IMPORT_TOO_MANY_ROWS",
            f"This import was started for {total_rows} rows, and more were sent. Start a new import for the whole file.",
            meta={"total_rows": total_rows},
        )


class LeadImportNotCheckedError(RevenueServiceError):
    """409: Some rows of the file have not been checked yet; nothing is imported until all are."""

    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
            meta={"checked": checked, "total": total},
        )


class LeadImportHasErrorsError(RevenueServiceError):
    """409: Rows with errors, and the person did not ask to skip them."""

    def __init__(self, error_rows: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "LEAD_IMPORT_HAS_ERRORS",
            f"{error_rows} row(s) have errors. Fix them in the file and check it again, or import with those rows skipped.",
            meta={"error_rows": error_rows},
        )


class LeadImportFailedError(RevenueServiceError):
    """500: Writing the leads failed; nothing was imported."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "LEAD_IMPORT_FAILED",
            "The import failed and nothing was imported. Try again; if it fails again, tell your administrator.",
            meta={"import_id": str(import_id)},
        )


class CampaignImportNotFoundError(RevenueServiceError):
    """404: No such campaign daily results import in the organization."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND, "CAMPAIGN_IMPORT_NOT_FOUND", f"Campaign import '{import_id}' not found"
        )


class CampaignImportClosedError(RevenueServiceError):
    """409: The import already ran or failed."""

    def __init__(self, import_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CAMPAIGN_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
            meta={"status": import_status},
        )


class CampaignImportTooManyRowsError(RevenueServiceError):
    """422: More rows sent than the import was started for."""

    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CAMPAIGN_IMPORT_TOO_MANY_ROWS",
            f"This import was started for {total_rows} rows, and more were sent.",
            meta={"total_rows": total_rows},
        )


class CampaignImportNotCheckedError(RevenueServiceError):
    """409: Some rows are still unchecked."""

    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CAMPAIGN_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
            meta={"checked": checked, "total": total},
        )


class CampaignImportHasErrorsError(RevenueServiceError):
    """409: Rows have errors and skip_errors was not chosen."""

    def __init__(self, error_rows: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CAMPAIGN_IMPORT_HAS_ERRORS",
            f"{error_rows} row(s) have errors. Fix them or choose to skip rows with errors.",
            meta={"error_rows": error_rows},
        )


class CampaignImportFailedError(RevenueServiceError):
    """500: Writing daily campaign results failed; nothing was imported."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "CAMPAIGN_IMPORT_FAILED",
            "The campaign results import failed and nothing was saved.",
            meta={"import_id": str(import_id)},
        )


class ClientImportNotFoundError(RevenueServiceError):
    """404: No such customer import in the organization."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "CLIENT_IMPORT_NOT_FOUND", f"Customer import '{import_id}' not found")


class ClientImportClosedError(RevenueServiceError):
    """409: The import already ran (or failed); start a new one to import the file again."""

    def __init__(self, import_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CLIENT_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
            meta={"status": import_status},
        )


class ClientImportTooManyRowsError(RevenueServiceError):
    """422: More rows sent than the file was said to have when the import started."""

    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CLIENT_IMPORT_TOO_MANY_ROWS",
            f"This import was started for {total_rows} rows, and more were sent. Start a new import for the whole file.",
            meta={"total_rows": total_rows},
        )


class ClientImportNotCheckedError(RevenueServiceError):
    """409: Some rows of the file have not been checked yet; nothing is imported until all are."""

    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CLIENT_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
            meta={"checked": checked, "total": total},
        )


class ClientImportHasErrorsError(RevenueServiceError):
    """409: Rows with errors, and the person did not ask to skip them."""

    def __init__(self, error_rows: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CLIENT_IMPORT_HAS_ERRORS",
            f"{error_rows} row(s) have errors. Fix them in the file and check it again, or import with those rows skipped.",
            meta={"error_rows": error_rows},
        )


class ClientImportFailedError(RevenueServiceError):
    """500: Writing the customers failed; nothing was imported."""

    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "CLIENT_IMPORT_FAILED",
            "The import failed and nothing was imported. Try again; if it fails again, tell your administrator.",
            meta={"import_id": str(import_id)},
        )


class TenderNotFoundError(RevenueServiceError):
    def __init__(self, tender_id: Optional[str] = None) -> None:
        msg = f"Tender '{tender_id}' not found" if tender_id else "Tender not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TENDER_NOT_FOUND", msg)


class TenderDocumentNotFoundError(RevenueServiceError):
    def __init__(self, doc_item_id: Optional[str] = None) -> None:
        msg = f"Tender document item '{doc_item_id}' not found" if doc_item_id else "Tender document item not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TENDER_DOCUMENT_NOT_FOUND", msg)


class CampaignNotFoundError(RevenueServiceError):
    def __init__(self, campaign_id: Optional[str] = None) -> None:
        msg = f"Campaign '{campaign_id}' not found" if campaign_id else "Campaign not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CAMPAIGN_NOT_FOUND", msg)


class MeetingAlreadyLoggedError(RevenueServiceError):
    """409: This meeting has already been logged as an activity on this record."""

    def __init__(self, meeting_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "MEETING_ALREADY_LOGGED",
            "This meeting is already on this record's history.",
            meta={"meeting_id": str(meeting_id)},
        )


class HistoryTargetInvalidError(RevenueServiceError):
    """422: Unified activity history requires exactly one anchor id."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            "Provide exactly one of client_id, lead_id, opportunity_id, or contract_id.",
        )


class LetterheadImageInvalidError(RevenueServiceError):
    """422: A letterhead image that is not a PNG or JPEG, is empty, or is too large."""

    def __init__(self, detail_msg: str) -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "LETTERHEAD_IMAGE_INVALID", detail_msg)


class LetterheadImageNotFoundError(RevenueServiceError):
    """404: The organization has no letterhead image in that place."""

    def __init__(self, part: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "LETTERHEAD_IMAGE_NOT_FOUND", f"No {part} image is set.")


class ProposalNotUploadedError(RevenueServiceError):
    """409: The proposal is written in FBOS; it takes a file only once switched to an uploaded one."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROPOSAL_NOT_UPLOADED",
            "This proposal is written in FBOS. Switch it to an uploaded file first.",
        )


class ProposalFileTypeNotAllowedError(RevenueServiceError):
    """422: An uploaded proposal is a PDF or a Word document."""

    def __init__(self, mime_type: Optional[str], allowed: tuple[str, ...]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROPOSAL_FILE_TYPE_NOT_ALLOWED",
            "The proposal file must be a PDF or a Word document.",
            meta={"mime_type": mime_type, "allowed": list(allowed)},
        )


class ProposalFileRequiredError(RevenueServiceError):
    """422: An uploaded proposal goes to the customer only with its file."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROPOSAL_FILE_REQUIRED",
            "Upload the proposal file before sending it.",
        )


class ProposalServicesRequiredError(RevenueServiceError):
    """422: An uploaded proposal names its services and prices, which give the opportunity's value."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROPOSAL_SERVICES_REQUIRED",
            "Add the services and their prices before sending the proposal. They give the opportunity's value "
            "and the quotation's lines.",
        )


class ClientAdminRequiredError(RevenueServiceError):
    """403: Only a client administrator may delete records."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "CLIENT_ADMIN_REQUIRED",
            "Only a client administrator can delete this.",
        )


class DeleteBlockedError(RevenueServiceError):
    """409: Financial or signed contract records prevent deletion."""

    def __init__(self, blockers: list[Any], message: Optional[str] = None) -> None:
        serialized = [b.model_dump() if hasattr(b, "model_dump") else dict(b) for b in blockers]
        first = serialized[0]["message"] if serialized else "This record cannot be deleted."
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DELETE_BLOCKED",
            message or first,
            meta={"blockers": serialized},
        )


class DeleteIncompleteError(RevenueServiceError):
    """503: Cleanup in another service failed before local deletion."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DELETE_INCOMPLETE",
            "Some linked records couldn't be removed. Nothing here was deleted; try again.",
        )


class AmcSettingsInvalidError(RevenueServiceError):
    """422: AMC settings list or item is invalid."""

    def __init__(self, message: str, field: Optional[str] = None) -> None:
        meta = {"field": field} if field else None
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "AMC_SETTINGS_INVALID", message, meta=meta)


class AmcSettingInUseError(RevenueServiceError):
    """409: An AMC setting key is already used by a plan version."""

    def __init__(self, keys: list[str]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_SETTING_IN_USE",
            "One or more AMC settings are used by existing AMC plans. Deactivate them instead of removing or changing them.",
            meta={"keys": keys},
        )


class AmcPlanNotFoundError(RevenueServiceError):
    """404: AMC plan or version not found."""

    def __init__(self, plan_id: Optional[str] = None) -> None:
        message = f"AMC plan '{plan_id}' not found" if plan_id else "AMC plan not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "AMC_PLAN_NOT_FOUND", message)


class AmcPlanOfferingInvalidError(RevenueServiceError):
    """422: Billed-as offering for an AMC plan must be an active offering in the same org with product_line 'amc'."""

    def __init__(self, message: str = "Choose an active offering with product line 'amc'.") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "AMC_PLAN_OFFERING_INVALID", message)


class AmcPlanTermsInvalidError(RevenueServiceError):
    """422: AMC plan terms failed validation."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "AMC_PLAN_TERMS_INVALID",
            message,
            meta={"field": field},
        )


class AmcOptionsInvalidError(RevenueServiceError):
    """422: Offering AMC options configuration is invalid."""

    def __init__(self, message: str, field: Optional[str] = None) -> None:
        meta = {"field": field} if field else None
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "AMC_OPTIONS_INVALID", message, meta=meta)


class AmcChoiceMissingError(RevenueServiceError):
    """422: One or more quotation lines requiring an AMC choice were not answered."""

    def __init__(self, quotation_line_nos: list[int]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "AMC_CHOICE_MISSING",
            "Choose an AMC plan or 'No AMC' for every quotation line that offers an AMC.",
            meta={"quotation_line_nos": quotation_line_nos},
        )


class AmcChoiceInvalidError(RevenueServiceError):
    """422: An AMC choice is malformed or refers to a line without AMC options."""

    def __init__(self, message: str, quotation_line_no: Optional[int] = None) -> None:
        meta = {"quotation_line_no": quotation_line_no} if quotation_line_no is not None else None
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "AMC_CHOICE_INVALID", message, meta=meta)


class AmcRequiredError(RevenueServiceError):
    """422: A quotation line requires an AMC and cannot be declined."""

    def __init__(self, quotation_line_no: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "AMC_REQUIRED",
            f"Line {quotation_line_no} requires an AMC plan.",
            meta={"quotation_line_no": quotation_line_no},
        )


class AmcPlanNotOfferedError(RevenueServiceError):
    """422: The chosen AMC plan is not an active AMC option for that offering."""

    def __init__(self, plan_id: uuid.UUID, quotation_line_no: Optional[int] = None) -> None:
        meta: dict[str, Any] = {"plan_id": str(plan_id)}
        if quotation_line_no is not None:
            meta["quotation_line_no"] = quotation_line_no
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "AMC_PLAN_NOT_OFFERED",
            "That AMC plan is not offered for this line.",
            meta=meta,
        )


class AmcAlreadyExistsError(RevenueServiceError):
    """409: This quotation line already has an active/pending AMC."""

    def __init__(self, quotation_line_no: int, amc_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_ALREADY_EXISTS",
            f"Line {quotation_line_no} already has AMC {amc_no}.",
            meta={"quotation_line_no": quotation_line_no, "amc_no": amc_no},
        )


class AmcNotFoundError(RevenueServiceError):
    """404: AMC not found."""

    def __init__(self, amc_id: Optional[str] = None) -> None:
        message = f"AMC '{amc_id}' not found" if amc_id else "AMC not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "AMC_NOT_FOUND", message)


class AmcAlreadyBilledError(RevenueServiceError):
    """409: Part of this AMC is already invoiced, so start date or price can no longer change."""

    def __init__(self, invoice_id: Optional[uuid.UUID] = None) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_ALREADY_BILLED",
            "Part of this AMC is already invoiced, so its start date and price can no longer be changed.",
            meta={"invoice_id": str(invoice_id)} if invoice_id else None,
        )


class AmcDeviceAlreadyCoveredError(RevenueServiceError):
    """409: This Inventory device is already covered by another active AMC."""

    def __init__(self, amc_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_DEVICE_ALREADY_COVERED",
            f"This device is already covered by active AMC {amc_no}.",
            meta={"amc_no": amc_no},
        )


class AmcUsageNotFoundError(RevenueServiceError):
    """404: AMC usage entry not found."""

    def __init__(self, entry_id: Optional[str] = None) -> None:
        message = f"AMC usage entry '{entry_id}' not found" if entry_id else "AMC usage entry not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "AMC_USAGE_NOT_FOUND", message)


class AmcNotActiveError(RevenueServiceError):
    """409: Usage can only be recorded on an active or expiring AMC."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_NOT_ACTIVE",
            f"Usage can only be recorded on an active or expiring AMC (current status: {current_status}).",
            meta={"status": current_status},
        )


class AmcContractManagedOnAmcError(RevenueServiceError):
    """409: AMC contracts are changed from the AMC screen so the AMC stays in sync."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "AMC_CONTRACT_MANAGED_ON_AMC",
            "Change it on the AMC page.",
        )


# --- Key accounts & market segments -------------------------------------------


class KeyAccountManageRequiredError(RevenueServiceError):
    """403: Changing key account status or account manager requires revenue.key_account.manage."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "KEY_ACCOUNT_MANAGE_REQUIRED",
            "You need the 'revenue.key_account.manage' permission to change key account settings.",
            meta={"required_permission": "revenue.key_account.manage"},
        )


class NotKeyAccountError(RevenueServiceError):
    """409: Account plans can only be created for customers marked as key accounts."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "NOT_KEY_ACCOUNT",
            "Mark this customer as a key account before creating an account plan.",
        )


class AccountPlanNotFoundError(RevenueServiceError):
    """404: Account plan not found."""

    def __init__(self, plan_id: Optional[str] = None) -> None:
        message = f"Account plan '{plan_id}' not found" if plan_id else "Account plan not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "ACCOUNT_PLAN_NOT_FOUND", message)


class DuplicateAccountPlanError(RevenueServiceError):
    """409: Only one account plan per customer per period_label."""

    def __init__(self, period_label: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_ACCOUNT_PLAN",
            f"An account plan for '{period_label}' already exists on this customer.",
        )


class AccountPlanVersionConflictError(RevenueServiceError):
    """409: Version in PATCH body does not match current account plan version."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "VERSION_CONFLICT",
            f"The resource was modified by another request. Current version is {current_version}.",
            meta={"current_version": current_version},
        )


class MarketSegmentNotFoundError(RevenueServiceError):
    """404: Market segment not found."""

    def __init__(self, segment_id: Optional[str] = None) -> None:
        message = f"Market segment '{segment_id}' not found" if segment_id else "Market segment not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "MARKET_SEGMENT_NOT_FOUND", message)


class MarketSegmentCodeTakenError(RevenueServiceError):
    """409: Market segment code already used in this organization."""

    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "MARKET_SEGMENT_CODE_TAKEN",
            f"Market segment with code '{code}' already exists.",
        )


class InvalidMarketSegmentError(RevenueServiceError):
    """422: Selected market segment does not exist in this organization or is archived."""

    def __init__(self, message: str = "Market segment not found or is archived.") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_MARKET_SEGMENT", message)


class InvalidFilterError(RevenueServiceError):
    """422: Invalid query parameter filter."""

    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_FILTER", message)


class FinanceServiceUnavailableError(RevenueServiceError):
    """503: Money (the finance service), which keeps invoices and the tax setup, could not be reached."""

    def __init__(
        self, message: str = "Billing could not be reached right now, so nothing was saved. Try again shortly.",
    ) -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "FINANCE_SERVICE_UNAVAILABLE", message)


class DataFileImportNotFoundError(RevenueServiceError):
    """404: No such file import in the organization (or the caller may not use any of its kinds)."""

    def __init__(self, file_import_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "DATA_FILE_IMPORT_NOT_FOUND", f"File import '{file_import_id}' not found")


class DataFilePartNotFoundError(RevenueServiceError):
    """404: The import named as a part of the file does not exist in this organization."""

    def __init__(self, kind: str, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND,
            "DATA_FILE_PART_NOT_FOUND",
            f"The {kind} import '{import_id}' was not found. Start it first, then attach it to the file.",
        )


class DataFilePartMismatchError(RevenueServiceError):
    """422: The import named as a part is not of that kind, or was started for another number of rows."""

    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "DATA_FILE_PART_MISMATCH", message)


class DataFilePartAlreadyAttachedError(RevenueServiceError):
    """409: This kind of part is already attached, and its import already ran: it cannot be swapped."""

    def __init__(self, kind: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DATA_FILE_PART_ALREADY_IMPORTED",
            f"The {kind} of this file are already imported, so another import cannot take their place.",
        )


# ---------------------------------------------------------------- prospecting


class EncryptionUnavailableError(RevenueServiceError):
    """503: A key cannot be saved until the server has a valid FIELD_ENCRYPTION_KEY."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "ENCRYPTION_UNAVAILABLE",
            "Keys can't be saved right now. Ask an administrator to set up field encryption on the server.",
        )


class KeyCheckNotAvailableError(RevenueServiceError):
    """409: The provider documents no free call to test a key with, so none is made."""

    def __init__(self, provider: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "KEY_CHECK_NOT_AVAILABLE",
            f"{provider} has no documented free call to test a key; it is checked by its first real use.",
        )


class ProviderKeyNotSavedError(RevenueServiceError):
    """409: There is no saved, usable key for this provider to test."""

    def __init__(self, provider: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "KEY_NOT_SAVED", f"No usable {provider} key is saved.")


class ProspectNotFoundError(RevenueServiceError):
    """404: Prospect not found in this organization."""

    def __init__(self, prospect_id: Optional[str] = None) -> None:
        message = f"Prospect '{prospect_id}' not found" if prospect_id else "Prospect not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "PROSPECT_NOT_FOUND", message)


class ProspectNotOwnerError(RevenueServiceError):
    """403: A prospect somebody handles is worked by them, or by someone who may assign leads."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PROSPECT_NOT_OWNER",
            "Someone else handles this prospect. Only they, or a sales manager, can do this.",
        )


class ProspectAssigneeNotAllowedError(RevenueServiceError):
    """422: The person can't be given prospects: inactive, or without prospect write access."""

    def __init__(self, user_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROSPECT_ASSIGNEE_NOT_ALLOWED",
            "This person can't take prospects: they need to be active and allowed to work prospects.",
            meta={"user_id": str(user_id)},
        )


class ProspectsNotUpdatableError(RevenueServiceError):
    """409: Some prospects of a bulk change can't take it; none were changed."""

    def __init__(self, prospects: list[dict]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECTS_NOT_UPDATABLE",
            f"{len(prospects)} of the selected prospects can't be changed (handled by someone else, already a lead, or removed). Nothing was changed.",
            meta={"prospects": prospects},
        )


class ProspectMatchesFoundError(RevenueServiceError):
    """409: Existing leads or customers look like this prospect; the caller must confirm."""

    def __init__(self, matches: dict) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECT_MATCHES_FOUND",
            "Existing leads or customers look like this prospect. Check them, then send confirm_matches to add it anyway.",
            meta=matches,
        )


class DoNotContactError(RevenueServiceError):
    """409: The person, phone number or domain is on the do-not-contact list."""

    def __init__(self, entries: list[dict]) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DO_NOT_CONTACT",
            "This contact is on the do-not-contact list.",
            meta={"entries": entries},
        )


class CountryBlockedError(RevenueServiceError):
    """409: The prospect's country (or an unknown one) is not cleared for this kind of contact."""

    def __init__(self, country: Optional[str], rule: str, action: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "COUNTRY_BLOCKED",
            f"The country rule ({rule}) does not allow this: {action}. A manager can review the country's rule.",
            meta={"country": country, "rule": rule, "action": action},
        )


class InvalidCountryError(RevenueServiceError):
    """422: A country must be a two-letter ISO code."""

    def __init__(self, value: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_COUNTRY", f"'{value}' is not a two-letter country code."
        )


class ProspectSearchNotFoundError(RevenueServiceError):
    """404: Saved search not found."""

    def __init__(self, search_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "PROSPECT_SEARCH_NOT_FOUND", f"Saved search '{search_id}' not found")


class DoNotContactEntryNotFoundError(RevenueServiceError):
    """404: Do-not-contact entry not found."""

    def __init__(self, entry_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND, "DO_NOT_CONTACT_ENTRY_NOT_FOUND", f"Do-not-contact entry '{entry_id}' not found"
        )


class ProspectNotRevealableError(RevenueServiceError):
    """409: Only people found through Apollo can have their contact revealed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECT_NOT_REVEALABLE",
            "Contacts can be revealed only for people found through Apollo.",
        )


class RevealInProgressError(RevenueServiceError):
    """409: A reveal for this person is running, or ended with an unknown result (possibly charged)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "REVEAL_IN_PROGRESS",
            "A reveal for this person is already running, or an earlier one timed out and its cost is unknown. Nothing more was charged.",
        )


class CreditLimitReachedError(RevenueServiceError):
    """409: The month's Apollo credits (including those held for running reveals) are used up."""

    def __init__(self, limit: int, used: int, needed: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CREDIT_LIMIT_REACHED",
            f"This month's Apollo credit limit ({limit}) would be exceeded: {used} used, {needed} needed.",
            meta={"limit": limit, "used": used, "needed": needed},
        )


class ApolloNotConfiguredError(RevenueServiceError):
    """503: This company has not saved an Apollo key (or it can no longer be read)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE, "APOLLO_NOT_CONFIGURED", "Apollo is not set up for this company: save its Apollo key in Prospecting setup."
        )


class ApolloAuthFailedError(RevenueServiceError):
    """502: Apollo refused the server's key (401/403)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_502_BAD_GATEWAY,
            "APOLLO_AUTH_FAILED",
            "Apollo did not accept this server's key or plan for that request. Nothing was charged.",
        )


class ApolloRejectedRequestError(RevenueServiceError):
    """422: Apollo rejected the request's parameters."""

    def __init__(self, detail: Optional[str] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "APOLLO_REJECTED_REQUEST",
            "Apollo did not accept these search details." + (f" {detail}" if detail else ""),
        )


class ApolloRateLimitedError(RevenueServiceError):
    """429: Apollo's rate limit; try again after `retry_after_seconds`."""

    def __init__(self, retry_after_seconds: Optional[int]) -> None:
        super().__init__(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "APOLLO_RATE_LIMITED",
            "Apollo is limiting requests right now. Try again shortly. Nothing was charged.",
            meta={"retry_after_seconds": retry_after_seconds},
            headers={"Retry-After": str(retry_after_seconds)} if retry_after_seconds else None,
        )


class ApolloTimeoutError(RevenueServiceError):
    """504: Apollo did not answer in time."""

    def __init__(self, charged_unknown: bool = False) -> None:
        super().__init__(
            status.HTTP_504_GATEWAY_TIMEOUT,
            "APOLLO_TIMEOUT",
            "Apollo did not answer in time."
            + (" Whether credits were used is unknown, so they stay held." if charged_unknown else ""),
            meta={"charge_unknown": charged_unknown},
        )


class ApolloUnavailableError(RevenueServiceError):
    """502: Apollo could not be reached or answered with a server error."""

    def __init__(self, charged_unknown: bool = False) -> None:
        super().__init__(
            status.HTTP_502_BAD_GATEWAY,
            "APOLLO_UNAVAILABLE",
            "Apollo could not be reached right now."
            + (" Whether credits were used is unknown, so they stay held." if charged_unknown else ""),
            meta={"charge_unknown": charged_unknown},
        )


class FindContactNeedsDetailsError(RevenueServiceError):
    """422: Apollo needs the person's name and their company or website to find them."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "FIND_CONTACT_NEEDS_DETAILS",
            "Add the contact's name and the company (or its website) to this lead first.",
        )


class FindContactNothingToFillError(RevenueServiceError):
    """409: The lead already has an email, and only blank fields are filled."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "FIND_CONTACT_NOTHING_TO_FILL",
            "This lead already has an email. Find contact fills blank details only, so nothing was searched or charged.",
        )


class ProspectRejectedError(RevenueServiceError):
    """409: A rejected prospect gets no contact revealed; shortlist it again first."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECT_REJECTED",
            "This prospect was rejected, so no contact will be revealed for it. Shortlist it again first.",
        )


class ApolloOutOfCreditsError(RevenueServiceError):
    """502: Apollo itself has no credits left on the account (not FBOS's monthly limit)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_502_BAD_GATEWAY,
            "APOLLO_OUT_OF_CREDITS",
            "The Apollo account has no credits left. Nothing was charged.",
        )


class ApolloUnexpectedResponseError(RevenueServiceError):
    """502: Apollo answered something this server does not understand."""

    def __init__(self, upstream_status: int, charge_unknown: bool) -> None:
        super().__init__(
            status.HTTP_502_BAD_GATEWAY,
            "APOLLO_UNEXPECTED_RESPONSE",
            "Apollo answered something unexpected."
            + (" Whether credits were used is unknown, so they stay held." if charge_unknown else ""),
            meta={"upstream_status": upstream_status, "charge_unknown": charge_unknown},
        )


class CountryNotSupportedError(RevenueServiceError):
    """422: The country has no Apollo location name here, so a search can't be limited to it."""

    def __init__(self, country: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "COUNTRY_NOT_SUPPORTED",
            f"Searching in '{country}' is not supported yet.",
        )


class ConflictingLocationError(RevenueServiceError):
    """422: A person location names a different country than the one searched."""

    def __init__(self, location: str, country: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CONFLICTING_LOCATION",
            f"The location '{location}' is in a different country than the one searched ({country}).",
            meta={"location": location, "country": country},
        )


class FreeMailDomainError(RevenueServiceError):
    """422: A free mail provider's domain can't be a do-not-contact domain (it would block everyone using it)."""

    def __init__(self, domain: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "FREE_MAIL_DOMAIN",
            f"'{domain}' is a free mail provider. List the person's email address instead.",
        )


class CreditUseNotFoundError(RevenueServiceError):
    """404: Credit use not found."""

    def __init__(self, use_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "CREDIT_USE_NOT_FOUND", f"Credit use '{use_id}' not found")


class CreditUseNotOpenError(RevenueServiceError):
    """409: Only a held (reserved) credit use can be resolved."""

    def __init__(self, current: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "CREDIT_USE_NOT_OPEN",
            f"This credit use is already {current}.", meta={"status": current},
        )


class CreditUseTooRecentError(RevenueServiceError):
    """409: A hold is resolved only after Apollo's call has surely ended."""

    def __init__(self, minutes: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "CREDIT_USE_TOO_RECENT",
            f"This hold is younger than {minutes} minutes: the call may still be running. Try again later.",
            meta={"minutes": minutes},
        )


class RevealStillPendingError(RevenueServiceError):
    """409: The mobile is still waiting for Apollo: poll it instead."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "REVEAL_STILL_PENDING",
            "Apollo is still working on this mobile reveal. Poll it instead of resolving it.",
        )


class RunAlreadyRunningError(RevenueServiceError):
    """409: A run of this source and country is running (or was just started by someone else)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "RUN_ALREADY_RUNNING",
            "A run of this source for this country is already running. Wait for it to finish.",
        )


class SourceNotConfiguredError(RevenueServiceError):
    """409: This company has saved no key for the source, so it cannot be run."""

    def __init__(self, source: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SOURCE_NOT_CONFIGURED",
            f"'{source}' has no key saved for this company, so it cannot run. Add it in Prospecting setup.",
            meta={"source": source},
        )


class ProspectHasNoWebsiteError(RevenueServiceError):
    """409: The prospect has no website or domain to read."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECT_HAS_NO_WEBSITE",
            "This prospect has no website or domain. Add one first.",
        )


class ProspectNeedsDomainError(RevenueServiceError):
    """409: People can be searched by a company's domain; this prospect has none."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROSPECT_NEEDS_DOMAIN",
            "This prospect has no domain. Add its website, or search companies by name (search_companies_by_name, 1 credit a page).",
        )


class ParentProspectInvalidError(RevenueServiceError):
    """409: People can only be linked to a company or domain prospect."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PARENT_PROSPECT_INVALID",
            "People can only be linked to a company or domain prospect.",
        )
