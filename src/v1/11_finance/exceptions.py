"""Finance errors: each answers `{"detail": {code, message, status[, details][, meta]}}`."""
import uuid
from datetime import date
from typing import Any, Optional

from fastapi import HTTPException, status


class FinanceServiceError(HTTPException):
    """An error with a status and a stable code; also used to relay identity's own errors."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: Optional[list[dict[str, str]]] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        detail: dict[str, Any] = {"code": code, "message": message, "status": status_code}
        if details:
            detail["details"] = details
        if meta:
            detail["meta"] = meta
        super().__init__(status_code=status_code, detail=detail)


class AuthenticationRequiredError(FinanceServiceError):
    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "AUTHENTICATION_REQUIRED", "Bearer token required")


class AuthServiceUnavailableError(FinanceServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class ApprovalsUnavailableError(FinanceServiceError):
    """503: Approvals (the control service) could not be reached; nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APPROVALS_UNAVAILABLE",
            "Approvals could not be reached right now, so nothing was changed. Try again shortly.",
        )


class PermissionDeniedError(FinanceServiceError):
    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


class ValidationFailedError(FinanceServiceError):
    def __init__(self, field: str, issue: str) -> None:
        super().__init__(
            422,
            "VALIDATION_ERROR",
            "One or more fields are invalid.",
            details=[{"field": field, "issue": issue}],
        )


class NotFoundError(FinanceServiceError):
    def __init__(self, code: str, what: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, code, f"{what} not found")


class ExpenseNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("EXPENSE_NOT_FOUND", "Expense")


class ExpenseCategoryNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("EXPENSE_CATEGORY_NOT_FOUND", "Expense category")


class InvestmentNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("INVESTMENT_NOT_FOUND", "Investment")


class IncomeEntryNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("INCOME_ENTRY_NOT_FOUND", "Income entry")


class ConflictError(FinanceServiceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, code, message)


class ExpenseNotPendingError(ConflictError):
    def __init__(self, current: str) -> None:
        super().__init__("EXPENSE_NOT_PENDING", f"Only an expense waiting for approval can be decided (this one is {current})")


class SelfApprovalError(FinanceServiceError):
    def __init__(self, what: str = "an expense") -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "SELF_APPROVAL_NOT_ALLOWED",
            f"Someone else must approve {what} you recorded",
        )


class CategoryCodeTakenError(ConflictError):
    def __init__(self, code: str) -> None:
        super().__init__("EXPENSE_CATEGORY_CODE_TAKEN", f"An expense category with code '{code}' already exists")


class CategoryInactiveError(ConflictError):
    def __init__(self) -> None:
        super().__init__("EXPENSE_CATEGORY_INACTIVE", "This expense category is switched off; pick another")


class InvestmentHasIncomeError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "INVESTMENT_HAS_INCOME",
            "This investment has income recorded against it. Close it instead, or delete its income first",
        )


# --------------------------------------------------------------------------- ledger


class LedgerAccountNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("LEDGER_ACCOUNT_NOT_FOUND", "Account")


class JournalEntryNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("JOURNAL_ENTRY_NOT_FOUND", "Journal entry")


class AccountingPeriodNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("ACCOUNTING_PERIOD_NOT_FOUND", "Accounting period")


class LedgerAccountCodeTakenError(ConflictError):
    def __init__(self, code: str) -> None:
        super().__init__("LEDGER_ACCOUNT_CODE_TAKEN", f"An account with code '{code}' already exists")


class SystemAccountChangeError(ConflictError):
    def __init__(self, field: str) -> None:
        super().__init__(
            "SYSTEM_ACCOUNT_LOCKED",
            f"This account is used by automatic postings, so its '{field}' cannot be changed (renaming is allowed)",
        )


class UnbalancedEntryError(FinanceServiceError):
    def __init__(self, debits, credits) -> None:
        super().__init__(
            422,
            "ENTRY_NOT_BALANCED",
            f"Debits ({debits:,.2f}) and credits ({credits:,.2f}) must be equal",
            meta={"debits": f"{debits:.2f}", "credits": f"{credits:.2f}"},
        )


class PeriodClosedError(ConflictError):
    def __init__(self, label: str) -> None:
        super().__init__(
            "PERIOD_CLOSED",
            f"The books for {label} are closed, so nothing dated in it can be recorded or changed. "
            "An accountant can reopen the month.",
        )


class BooksLockedError(ConflictError):
    def __init__(self, locked_through: date) -> None:
        super().__init__(
            "BOOKS_LOCKED",
            f"The books are locked up to {locked_through:%d %b %Y}, so nothing dated on or before it can be "
            "recorded or changed. An administrator can move the lock date.",
        )


class EntryNotPendingError(ConflictError):
    def __init__(self, current: str) -> None:
        super().__init__("ENTRY_NOT_PENDING", f"This entry is not waiting for approval (it is {current})")


class PeriodStateError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("PERIOD_STATE", message)


class SourceAlreadyPostedError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "SOURCE_ALREADY_POSTED",
            "This event was already posted with different lines; reverse it and post it under a new event",
        )


class EntryNotReversibleError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("ENTRY_NOT_REVERSIBLE", message)


# --------------------------------------------------------------------------- banking (Money plan phase 3)


class MoneyAccountNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("MONEY_ACCOUNT_NOT_FOUND", "Money account")


class MoneyAccountInUseError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("MONEY_ACCOUNT_IN_USE", message)


class BankImportNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("BANK_IMPORT_NOT_FOUND", "Statement import")


class BankImportStateError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("BANK_IMPORT_STATE", message)


class BankImportHasErrorsError(FinanceServiceError):
    def __init__(self, error_count: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "BANK_IMPORT_HAS_ERRORS",
            f"This statement import has {error_count} row error(s); fix them or choose to skip errors.",
            meta={"rows_error": error_count},
        )


class BankTransactionNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("BANK_TRANSACTION_NOT_FOUND", "Statement line")


class ReconciledLineError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "RECONCILED_LINE",
            "This line is in a finished reconciliation; undo that reconciliation first",
        )


class LineAlreadyMatchedError(ConflictError):
    def __init__(self, message: str = "Unmatch this line first") -> None:
        super().__init__("LINE_ALREADY_MATCHED", message)


class MoneyTransferNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("MONEY_TRANSFER_NOT_FOUND", "Transfer")


class BankRuleNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("BANK_RULE_NOT_FOUND", "Banking rule")


class ReconciliationNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("RECONCILIATION_NOT_FOUND", "Reconciliation")


class ReconciliationStateError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("RECONCILIATION_STATE", message)


# --- Billing (moved from the CRM with invoices, payments and tax, Money plan phase 2) ---


class ClientNotFoundError(FinanceServiceError):
    """404: Customer (`clients` table) not found or outside the caller's scope."""

    def __init__(self, client_id: Optional[str] = None) -> None:
        message = f"Customer '{client_id}' not found" if client_id else "Customer not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CLIENT_NOT_FOUND", message)


class InvalidDateRangeError(FinanceServiceError):
    """422: An end date falls before its start date."""

    def __init__(self, message: str = "end_date must be on or after start_date") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_DATE_RANGE", message)


class OfferingNotFoundError(FinanceServiceError):
    """404: Service offering not found."""

    def __init__(self, offering_id: Optional[str] = None) -> None:
        message = f"Service offering '{offering_id}' not found" if offering_id else "Service offering not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "OFFERING_NOT_FOUND", message)


class ClientAddressRequiredError(FinanceServiceError):
    """422: The customer has no billing address yet, and the document needs one (tax, the customer's copy)."""

    def __init__(self, client_id: uuid.UUID, client_name: str, action: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "CLIENT_ADDRESS_REQUIRED",
            f"Add {client_name}'s billing address before {action}.",
            meta={"client_id": str(client_id)},
        )


class InvalidStateTransitionError(FinanceServiceError):
    """409: The state machine does not allow this action from the current status."""

    def __init__(self, current_status: str, action: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVALID_STATE_TRANSITION",
            f"The state machine does not allow action '{action}' from current status '{current_status}'.",
        )


class PreconditionRequiredError(FinanceServiceError):
    """428: If-Match header is required for updates."""

    def __init__(self, message: str = "If-Match header is required for updates") -> None:
        super().__init__(status.HTTP_428_PRECONDITION_REQUIRED, "PRECONDITION_REQUIRED", message)


class VersionConflictError(FinanceServiceError):
    """412: If-Match ETag is stale."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            status.HTTP_412_PRECONDITION_FAILED,
            "VERSION_CONFLICT",
            f"The resource was modified by another request. Current version is {current_version}.",
            meta={"current_version": current_version},
        )


class ContractNotFoundError(FinanceServiceError):
    """404: Contract not found."""

    def __init__(self, contract_id: Optional[str] = None) -> None:
        message = f"Contract '{contract_id}' not found" if contract_id else "Contract not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CONTRACT_NOT_FOUND", message)


class InvoiceNotFoundError(FinanceServiceError):
    """404: Invoice or credit note not found."""

    def __init__(self, invoice_id: Optional[str] = None) -> None:
        message = f"Invoice '{invoice_id}' not found" if invoice_id else "Invoice not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "INVOICE_NOT_FOUND", message)


class NotAProformaError(FinanceServiceError):
    """409: Sending, cancelling or converting is for proforma invoices only."""

    def __init__(self, doc_type: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "NOT_A_PROFORMA", f"Only a proforma invoice can do this, not a {doc_type.replace('_', ' ')}.",
        )


class ProformaNotIssuableError(FinanceServiceError):
    """409: A proforma is not a tax document; it becomes one by being converted."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_NOT_ISSUABLE",
            "A proforma invoice isn't issued: convert it into a tax invoice and issue that.",
        )


class ProformaAlreadyConvertedError(FinanceServiceError):
    """409: The proforma was converted already; the tax invoice it became is named."""

    def __init__(self, invoice_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_ALREADY_CONVERTED",
            "This proforma invoice was already converted into a tax invoice.",
            meta={"converted_to_id": str(invoice_id)},
        )


class ProformaNotConvertibleError(FinanceServiceError):
    """409: A cancelled proforma isn't converted."""

    def __init__(self, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT, "PROFORMA_NOT_CONVERTIBLE", f"A {current_status} proforma invoice can't be converted.",
        )


class PaymentNotFoundError(FinanceServiceError):
    """404: Payment not found."""

    def __init__(self, payment_id: Optional[str] = None) -> None:
        message = f"Payment '{payment_id}' not found" if payment_id else "Payment not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "PAYMENT_NOT_FOUND", message)


class CollectionCaseNotFoundError(FinanceServiceError):
    """404: Collection case not found."""

    def __init__(self, case_id: Optional[str] = None) -> None:
        message = f"Collection case '{case_id}' not found" if case_id else "Collection case not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "COLLECTION_CASE_NOT_FOUND", message)


class InvoiceAlreadyIssuedError(FinanceServiceError):
    """409: Invoice is already issued and immutable."""

    def __init__(self, invoice_no: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVOICE_ALREADY_ISSUED",
            f"Invoice '{invoice_no}' is already issued and immutable.",
        )


class InvoicePdfNotAvailableError(FinanceServiceError):
    """501: Invoice PDF generation and storage is not implemented yet."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_501_NOT_IMPLEMENTED,
            "INVOICE_PDF_NOT_AVAILABLE",
            "Invoice PDF generation is not available yet.",
        )


class InvoiceNotIssuedError(FinanceServiceError):
    """409: Action requires the invoice to be issued."""

    def __init__(self, status_val: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INVOICE_NOT_ISSUED",
            f"Action requires invoice to be issued. Current status: '{status_val}'.",
        )


class InvoiceOverallocatedError(FinanceServiceError):
    """422 ALLOCATION_EXCEEDS_BALANCE: an allocation is larger than the invoice's balance due."""

    def __init__(self, balance_due: float, allocated: float) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_EXCEEDS_BALANCE",
            f"Allocation amount {allocated} exceeds invoice balance due of {balance_due}.",
        )


class AllocationClientMismatchError(FinanceServiceError):
    """422: A payment can only settle invoices of the customer who paid."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_CLIENT_MISMATCH",
            "A payment can only be allocated to invoices of the customer who made it.",
        )


class AllocationExceedsPaymentError(FinanceServiceError):
    """422 ALLOCATION_EXCEEDS_PAYMENT: sum of allocations > amount + TDS."""

    def __init__(self, available: float, allocated: float) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ALLOCATION_EXCEEDS_PAYMENT",
            f"Allocation amount {allocated} exceeds the payment's unallocated balance of {available}.",
        )


class IdempotencyKeyRequiredError(FinanceServiceError):
    """400: Idempotency-Key header is required for this request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_400_BAD_REQUEST,
            "IDEMPOTENCY_KEY_REQUIRED",
            "The Idempotency-Key header is required for this request",
        )


class InvalidWebhookSignatureError(FinanceServiceError):
    """400: Razorpay webhook signature missing or invalid."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_SIGNATURE",
            "Razorpay webhook signature verification failed",
        )


class LegacyWebhookUrlError(FinanceServiceError):
    """400: Webhook arrived at the legacy URL without a company key."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_400_BAD_REQUEST,
            "LEGACY_WEBHOOK_URL",
            "Use the company-specific webhook URL /webhooks/razorpay/{company_key}",
        )


class EncryptionUnavailableError(FinanceServiceError):
    """503: Gateway secrets and vendor account numbers cannot be stored or read until FIELD_ENCRYPTION_KEY is set."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "ENCRYPTION_UNAVAILABLE",
            "Secret encryption is not configured on this server. Set FIELD_ENCRYPTION_KEY and try again.",
        )


class GatewayNotConfiguredError(ConflictError):
    """409: Razorpay is not enabled or missing credentials for this company."""

    def __init__(self) -> None:
        super().__init__(
            "GATEWAY_NOT_CONFIGURED",
            "Connect and enable Razorpay in Settings before creating payment links.",
        )


class GatewayRequestError(FinanceServiceError):
    """502: Razorpay rejected or could not complete the request."""

    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_502_BAD_GATEWAY, "GATEWAY_ERROR", message)


class PaymentLinkNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("PAYMENT_LINK_NOT_FOUND", "Active payment link")


class PaymentLinkNotAllowedError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("PAYMENT_LINK_NOT_ALLOWED", message)


class PortalLinkNotFoundError(NotFoundError):
    """404: unknown, revoked or other-company portal link (all answered the same)."""

    def __init__(self) -> None:
        super().__init__("PORTAL_LINK_NOT_FOUND", "Link")


class MailUnavailableError(FinanceServiceError):
    """503: email can't be sent (not set up, or the mail service can't be reached); nothing was sent."""

    def __init__(self, *, maybe_sent: bool = False) -> None:
        # The request left but no clear answer came back: the reminder runner must not send it again.
        self.maybe_sent = maybe_sent
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "MAIL_SERVICE_UNAVAILABLE",
            "Email can't be sent right now. Nothing was sent; try again shortly.",
        )


class NotEmailableError(ConflictError):
    """409: only issued tax invoices, debit notes and credit notes are emailed from here."""

    def __init__(self, status_name: str) -> None:
        super().__init__("NOT_EMAILABLE", f"This document can't be emailed while it is {status_name.replace('_', ' ')}.")


class EmailAlreadySendingError(ConflictError):
    """409: a send with this Idempotency-Key is still going out."""

    def __init__(self) -> None:
        super().__init__("EMAIL_ALREADY_SENDING", "This email is already being sent.")


class IdempotencyKeyReusedError(ConflictError):
    """409: the Idempotency-Key was already used to email something else."""

    def __init__(self) -> None:
        super().__init__("IDEMPOTENCY_KEY_REUSED", "This Idempotency-Key was already used for another email.")


class PortalLinkConflictError(ConflictError):
    """409: another link for the customer was made at the same moment; nothing was changed."""

    def __init__(self) -> None:
        super().__init__("PORTAL_LINK_CONFLICT", "Another link for this customer was just made. Reload and try again.")


class OnlinePaymentUnavailableError(ConflictError):
    """409: the customer asked to pay online but the company has not set up online payments."""

    def __init__(self) -> None:
        super().__init__(
            "ONLINE_PAYMENT_UNAVAILABLE",
            "Online payment is not available. Please pay by bank transfer or UPI as shown on the invoice.",
        )


class ProjectImportNotFoundError(NotFoundError):
    """404: the projects import named by a payment or cost import is not this organization's (or does not exist)."""

    def __init__(self) -> None:
        super().__init__("PROJECT_IMPORT_NOT_FOUND", "Project import")


class ProjectImportNotRunError(ConflictError):
    """409: payments and costs run only after the projects of the same file are imported; the job stays open."""

    def __init__(self, project_status: str) -> None:
        super().__init__(
            "PROJECT_IMPORT_NOT_RUN",
            "The projects of this file are not imported yet"
            + (" (that import failed)." if project_status == "failed" else ". Import the projects first, then this part."),
        )
        self.detail["meta"] = {"must_run_first": "projects", "project_import_status": project_status}


class DeliveryUnavailableError(FinanceServiceError):
    """503: projects (kept by Delivery) could not be reached; nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DELIVERY_UNAVAILABLE",
            "Project records could not be reached right now, so nothing was changed. Try again shortly.",
        )


class CrmUnavailableError(FinanceServiceError):
    """503: customer, contract or offering records (kept by the CRM) could not be reached; nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "CRM_UNAVAILABLE",
            "Customer and contract records could not be reached right now, so nothing was changed. Try again shortly.",
        )


# --------------------------------------------------------------------------- payables (Money plan phase 4)


class VendorNotFoundError(NotFoundError):
    def __init__(self, vendor_id: Optional[str] = None) -> None:
        msg = f"Vendor '{vendor_id}' not found" if vendor_id else "Vendor not found"
        super().__init__("VENDOR_NOT_FOUND", msg)


class VendorAccountNumberMissingError(FinanceServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND,
            "VENDOR_ACCOUNT_NUMBER_MISSING",
            "No full account number is saved for this vendor",
        )


# --------------------------------------------------------------------------- recurring engine (Money plan phase 5)


class SubscriptionNotFoundError(NotFoundError):
    def __init__(self, subscription_id: Optional[str] = None) -> None:
        msg = f"Subscription '{subscription_id}' not found" if subscription_id else "Subscription not found"
        super().__init__("SUBSCRIPTION_NOT_FOUND", msg)


class SubscriptionReadOnlyError(FinanceServiceError):
    def __init__(self, message: str = "This subscription comes from a contract; change it on the contract.") -> None:
        super().__init__(status.HTTP_409_CONFLICT, "SUBSCRIPTION_READ_ONLY", message)


class SubscriptionStateError(FinanceServiceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, code, message)


class ChargeNotFoundError(NotFoundError):
    def __init__(self, charge_id: Optional[str] = None) -> None:
        msg = f"Charge '{charge_id}' not found" if charge_id else "Charge not found"
        super().__init__("CHARGE_NOT_FOUND", msg)


class ChargeAlreadyBilledError(FinanceServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CHARGE_ALREADY_BILLED",
            "This charge has already been billed on an invoice and cannot be removed.",
        )


class RecurringBillNotFoundError(NotFoundError):
    def __init__(self, recurring_bill_id: Optional[str] = None) -> None:
        msg = f"Recurring bill '{recurring_bill_id}' not found" if recurring_bill_id else "Recurring bill not found"
        super().__init__("RECURRING_BILL_NOT_FOUND", msg)


class RecurringBillStateError(FinanceServiceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(status.HTTP_409_CONFLICT, code, message)


class VendorCodeTakenError(ConflictError):
    def __init__(self, code: str) -> None:
        super().__init__("VENDOR_CODE_TAKEN", f"A vendor with code '{code}' already exists")


class VendorNameTakenError(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__("VENDOR_NAME_TAKEN", f"A vendor named '{name}' already exists")


class VendorHasBillsError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "VENDOR_HAS_BILLS",
            "This vendor has bills recorded against it and cannot be deleted; mark it inactive instead",
        )


class BillNotFoundError(NotFoundError):
    def __init__(self, bill_id: Optional[str] = None) -> None:
        msg = f"Bill '{bill_id}' not found" if bill_id else "Bill not found"
        super().__init__("BILL_NOT_FOUND", msg)


class DuplicateVendorInvoiceNoError(ConflictError):
    def __init__(self, invoice_no: str) -> None:
        super().__init__(
            "DUPLICATE_VENDOR_INVOICE_NO",
            f"A bill with vendor invoice number '{invoice_no}' already exists for this vendor",
        )


class BillStateError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__("BILL_STATE", message)


class BillHasAllocationsError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "BILL_HAS_ALLOCATIONS",
            "This bill has payments or vendor credits applied; reverse or remove them before voiding",
        )


class BillSelfApprovalError(FinanceServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "SELF_APPROVAL_NOT_ALLOWED",
            "Someone else must approve a bill you recorded",
        )


class VendorPaymentNotFoundError(NotFoundError):
    def __init__(self, payment_id: Optional[str] = None) -> None:
        super().__init__("VENDOR_PAYMENT_NOT_FOUND", f"Vendor payment '{payment_id}' not found" if payment_id else "Vendor payment not found")


class VendorCreditNotFoundError(NotFoundError):
    def __init__(self, credit_id: Optional[str] = None) -> None:
        super().__init__("VENDOR_CREDIT_NOT_FOUND", f"Vendor credit '{credit_id}' not found" if credit_id else "Vendor credit not found")


class PayablesAllocationError(FinanceServiceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(422, code, message)


class StatutoryPaymentNotFoundError(NotFoundError):
    def __init__(self, payment_id: Optional[str] = None) -> None:
        super().__init__("STATUTORY_PAYMENT_NOT_FOUND", f"Statutory payment '{payment_id}' not found" if payment_id else "Statutory payment not found")
