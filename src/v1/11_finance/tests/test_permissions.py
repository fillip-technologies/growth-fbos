"""Every route is guarded by a permission (`finance.*`, or billing's `revenue.*` codes: P2-d), and each code is in identity's catalog."""
from pathlib import Path
import re
import uuid

from fastapi.routing import APIRoute, iter_route_contexts
import pytest

from main import app
import permissions
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio

# Payment webhooks are checked by their HMAC signature (services/webhook_service.py), not a sign-in.
OPEN_PATHS = {
    "/health",
    "/v1/webhooks/razorpay",
    "/api/finance/v1/webhooks/razorpay",
    "/v1/webhooks/razorpay/{company_key}",
    "/api/finance/v1/webhooks/razorpay/{company_key}",
}
# Customer portal (step 7.6): the token is the credential.
PORTAL_PUBLIC_PATHS = (
    "/public/portal/{token}",
    "/public/portal/{token}/invoices",
    "/public/portal/{token}/invoices/{invoice_id}/pdf",
    "/public/portal/{token}/statement.pdf",
    "/public/portal/{token}/invoices/{invoice_id}/payment-link",
)
OPEN_PATHS |= {f"{prefix}{path}" for prefix in ("/v1", "/api/finance/v1") for path in PORTAL_PUBLIC_PATHS}
SOME_ID = uuid.uuid4()


def _api_routes() -> list:
    """Each route as mounted (FastAPI 0.143 keeps an included router as one entry in app.routes)."""
    return [c for c in iter_route_contexts(app.routes) if isinstance(c.original_route, APIRoute)]


async def test_routes_are_found():
    assert len(_api_routes()) >= 40


async def test_no_duplicate_method_and_path_routes():
    seen: dict[tuple[str, str], int] = {}
    for route in _api_routes():
        for method in sorted(route.methods or ()):
            key = (method, route.path)
            seen[key] = seen.get(key, 0) + 1
    duplicates = sorted(f"{method} {path} ({count}x)" for (method, path), count in seen.items() if count > 1)
    assert duplicates == []


async def test_every_route_is_guarded_unless_meant_to_be_open():
    def guarded(route) -> bool:
        names = [getattr(dep.dependency, "__name__", "") for dep in route.original_route.dependencies]
        return any(name.startswith("require_") or name == "verify_internal_caller" for name in names)

    unguarded = sorted(
        f"{sorted(route.methods)} {route.path}"
        for route in _api_routes()
        if route.path not in OPEN_PATHS and not guarded(route)
    )
    assert unguarded == []


@pytest.mark.parametrize(
    ("method", "path", "required_permission"),
    [
        ("get", "/expense-categories", permissions.EXPENSE_READ),
        ("post", "/expense-categories", permissions.SETUP_MANAGE),
        ("patch", f"/expense-categories/{SOME_ID}", permissions.SETUP_MANAGE),
        ("get", "/expenses", permissions.EXPENSE_READ),
        ("post", "/expenses", permissions.EXPENSE_WRITE),
        ("get", f"/expenses/{SOME_ID}", permissions.EXPENSE_READ),
        ("patch", f"/expenses/{SOME_ID}", permissions.EXPENSE_WRITE),
        ("delete", f"/expenses/{SOME_ID}", permissions.EXPENSE_WRITE),
        ("post", f"/expenses/{SOME_ID}/decisions", permissions.EXPENSE_APPROVE),
        ("get", "/investments", permissions.INVESTMENT_READ),
        ("post", "/investments", permissions.INVESTMENT_WRITE),
        ("get", f"/investments/{SOME_ID}", permissions.INVESTMENT_READ),
        ("patch", f"/investments/{SOME_ID}", permissions.INVESTMENT_WRITE),
        ("delete", f"/investments/{SOME_ID}", permissions.INVESTMENT_WRITE),
        ("get", "/income-entries", permissions.INVESTMENT_READ),
        ("post", "/income-entries", permissions.INVESTMENT_WRITE),
        ("patch", f"/income-entries/{SOME_ID}", permissions.INVESTMENT_WRITE),
        ("delete", f"/income-entries/{SOME_ID}", permissions.INVESTMENT_WRITE),
        ("get", "/settings", permissions.EXPENSE_READ),
        ("patch", "/settings", permissions.SETUP_MANAGE),
        ("get", "/summaries/finance?from=2026-10-01&to=2026-10-31", permissions.SUMMARY_READ),
        ("get", "/ledger-accounts", permissions.LEDGER_READ),
        ("post", "/ledger-accounts", permissions.LEDGER_MANAGE),
        ("get", f"/ledger-accounts/{SOME_ID}", permissions.LEDGER_READ),
        ("patch", f"/ledger-accounts/{SOME_ID}", permissions.LEDGER_MANAGE),
        ("get", f"/ledger-accounts/{SOME_ID}/transactions", permissions.LEDGER_READ),
        ("get", "/money-accounts", permissions.LEDGER_READ),
        ("get", "/journal-entries", permissions.LEDGER_READ),
        ("post", "/journal-entries", permissions.JOURNAL_WRITE),
        ("get", f"/journal-entries/{SOME_ID}", permissions.LEDGER_READ),
        ("post", f"/journal-entries/{SOME_ID}/reversals", permissions.JOURNAL_WRITE),
        ("get", "/trial-balance", permissions.LEDGER_READ),
        ("get", "/accounting-periods", permissions.LEDGER_READ),
        ("patch", f"/accounting-periods/{SOME_ID}", permissions.PERIOD_CLOSE),
        ("get", "/opening-balances", permissions.LEDGER_READ),
        ("put", "/opening-balances", permissions.LEDGER_MANAGE),
        # Banking (Money plan phase 3).
        ("get", "/banking/accounts", permissions.BANK_READ),
        ("post", "/banking/accounts", permissions.BANK_WRITE),
        ("get", f"/banking/accounts/{SOME_ID}", permissions.BANK_READ),
        ("patch", f"/banking/accounts/{SOME_ID}", permissions.BANK_WRITE),
        ("get", "/banking/imports/format", permissions.BANK_READ),
        ("post", f"/banking/accounts/{SOME_ID}/imports", permissions.BANK_WRITE),
        ("post", f"/banking/imports/{SOME_ID}/rows", permissions.BANK_WRITE),
        ("get", f"/banking/imports/{SOME_ID}", permissions.BANK_READ),
        ("get", f"/banking/imports/{SOME_ID}/rows", permissions.BANK_READ),
        ("post", f"/banking/imports/{SOME_ID}/run", permissions.BANK_WRITE),
        ("get", "/banking/transactions", permissions.BANK_READ),
        ("get", f"/banking/transactions/{SOME_ID}", permissions.BANK_READ),
        ("put", f"/banking/transactions/{SOME_ID}/categorize", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/exclude", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/reset", permissions.BANK_WRITE),
        ("get", f"/banking/transactions/{SOME_ID}/suggestions", permissions.BANK_READ),
        ("put", f"/banking/transactions/{SOME_ID}/matches", permissions.BANK_WRITE),
        ("delete", f"/banking/transactions/{SOME_ID}/matches", permissions.BANK_WRITE),
        ("post", "/banking/transactions/{SOME_ID}/payment".replace("{SOME_ID}", str(SOME_ID)), permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/expense", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/vendor-payment", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/statutory-payment", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/income", permissions.BANK_WRITE),
        ("post", f"/banking/transactions/{SOME_ID}/transfer", permissions.BANK_WRITE),
        ("get", "/banking/transfers", permissions.BANK_READ),
        ("post", "/banking/transfers", permissions.BANK_WRITE),
        ("get", f"/banking/transfers/{SOME_ID}", permissions.BANK_READ),
        ("patch", f"/banking/transfers/{SOME_ID}", permissions.BANK_WRITE),
        ("delete", f"/banking/transfers/{SOME_ID}", permissions.BANK_WRITE),
        ("get", "/banking/rules", permissions.BANK_READ),
        ("post", "/banking/rules", permissions.BANK_WRITE),
        ("post", "/banking/rules/apply", permissions.BANK_WRITE),
        ("get", f"/banking/rules/{SOME_ID}", permissions.BANK_READ),
        ("patch", f"/banking/rules/{SOME_ID}", permissions.BANK_WRITE),
        ("delete", f"/banking/rules/{SOME_ID}", permissions.BANK_WRITE),
        ("get", f"/banking/matches?record_type=payment&record_id={SOME_ID}", permissions.BANK_READ),
        ("get", f"/banking/accounts/{SOME_ID}/reconciliations", permissions.BANK_READ),
        ("post", f"/banking/accounts/{SOME_ID}/reconciliations", permissions.BANK_RECONCILE),
        ("get", f"/banking/reconciliations/{SOME_ID}", permissions.BANK_READ),
        ("post", f"/banking/reconciliations/{SOME_ID}/finish", permissions.BANK_RECONCILE),
        ("post", f"/banking/reconciliations/{SOME_ID}/undo", permissions.BANK_RECONCILE),
        # Billing (moved from the CRM with its revenue.* codes).
        ("get", "/invoices", permissions.INVOICE_READ),
        ("post", "/invoices", permissions.INVOICE_WRITE),
        ("post", f"/invoices/{SOME_ID}/write-offs", permissions.INVOICE_WRITE_OFF),
        ("get", f"/invoices/{SOME_ID}/payment-link", permissions.INVOICE_READ),
        ("post", f"/invoices/{SOME_ID}/payment-link", permissions.INVOICE_WRITE),
        ("delete", f"/invoices/{SOME_ID}/payment-link", permissions.INVOICE_WRITE),
        ("get", f"/customers/{SOME_ID}/portal-links", permissions.INVOICE_READ),
        ("post", f"/customers/{SOME_ID}/portal-links", permissions.INVOICE_WRITE),
        ("delete", f"/customers/{SOME_ID}/portal-links/{SOME_ID}", permissions.INVOICE_WRITE),
        ("get", f"/invoices/{SOME_ID}/email-draft", permissions.INVOICE_READ),
        ("post", f"/invoices/{SOME_ID}/emails", permissions.INVOICE_WRITE),
        ("get", f"/invoices/{SOME_ID}/emails", permissions.INVOICE_READ),
        ("get", f"/customers/{SOME_ID}/statement/email-draft", permissions.INVOICE_READ),
        ("post", f"/customers/{SOME_ID}/statement/emails", permissions.INVOICE_WRITE),
        ("get", f"/customers/{SOME_ID}/emails", permissions.INVOICE_READ),
        ("get", f"/customers/{SOME_ID}/reminder-settings", permissions.COLLECTION_READ),
        ("put", f"/customers/{SOME_ID}/reminder-settings", permissions.COLLECTION_WRITE),
        ("get", "/payments", permissions.PAYMENT_READ),
        ("post", "/payments", permissions.PAYMENT_WRITE),
        ("get", "/collection-cases", permissions.COLLECTION_READ),
        ("get", "/tax-registrations", permissions.TAX_READ),
        ("post", "/tax-registrations", permissions.TAX_MANAGE),
        ("get", "/billing-settings", permissions.TAX_READ),
        ("patch", "/billing-settings", permissions.TAX_MANAGE),
        ("get", "/billing-settings/online-payments", permissions.INVOICE_READ),
        ("get", "/billing-settings/razorpay", permissions.GATEWAY_MANAGE),
        ("put", "/billing-settings/razorpay", permissions.GATEWAY_MANAGE),
        ("post", "/billing-settings/razorpay/test", permissions.GATEWAY_MANAGE),
        ("get", "/billing-settings/razorpay/events", permissions.GATEWAY_MANAGE),
        ("post", f"/billing-settings/razorpay/events/{SOME_ID}/retry", permissions.GATEWAY_MANAGE),
        ("get", "/tds-receivables", permissions.TDS_RECEIVABLE_READ),
        ("get", f"/clients/{SOME_ID}/tax-profile", permissions.CLIENT_READ),
        # Vendors (Money plan phase 4).
        ("get", "/vendors", permissions.VENDOR_READ),
        ("post", "/vendors", permissions.VENDOR_WRITE),
        ("get", f"/vendors/{SOME_ID}", permissions.VENDOR_READ),
        ("patch", f"/vendors/{SOME_ID}", permissions.VENDOR_WRITE),
        ("delete", f"/vendors/{SOME_ID}", permissions.VENDOR_WRITE),
        ("get", "/bills/aging", permissions.BILL_READ),
        ("post", "/bills/preview", permissions.BILL_READ),
        ("get", "/bills", permissions.BILL_READ),
        ("post", "/bills", permissions.BILL_WRITE),
        ("get", f"/bills/{SOME_ID}", permissions.BILL_READ),
        ("patch", f"/bills/{SOME_ID}", permissions.BILL_WRITE),
        ("post", f"/bills/{SOME_ID}/submit", permissions.BILL_WRITE),
        ("post", f"/bills/{SOME_ID}/decisions", permissions.BILL_APPROVE),
        ("post", f"/bills/{SOME_ID}/void", permissions.BILL_WRITE),
        ("get", "/vendor-payments", permissions.BILL_READ),
        ("post", "/vendor-payments", permissions.BILL_PAY),
        ("get", f"/vendor-payments/{SOME_ID}", permissions.BILL_READ),
        ("post", f"/vendor-payments/{SOME_ID}/allocations", permissions.BILL_PAY),
        ("delete", f"/vendor-payments/{SOME_ID}", permissions.BILL_PAY),
        ("get", "/vendor-credits", permissions.BILL_READ),
        ("post", "/vendor-credits", permissions.BILL_PAY),
        ("get", f"/vendor-credits/{SOME_ID}", permissions.BILL_READ),
        ("post", f"/vendor-credits/{SOME_ID}/apply", permissions.BILL_PAY),
        ("delete", f"/vendor-credits/{SOME_ID}", permissions.BILL_PAY),
        ("get", "/statutory-payments", permissions.LEDGER_READ),
        ("post", "/statutory-payments", permissions.STATUTORY_WRITE),
        ("get", f"/statutory-payments/{SOME_ID}", permissions.LEDGER_READ),
        ("delete", f"/statutory-payments/{SOME_ID}", permissions.STATUTORY_WRITE),
        # Subscriptions (Money plan phase 5).
        ("get", "/subscriptions", permissions.SUBSCRIPTION_READ),
        ("get", "/subscriptions/mrr", permissions.SUBSCRIPTION_READ),
        ("get", "/subscriptions/margin", permissions.SUBSCRIPTION_READ),
        ("get", "/subscriptions/renewals", permissions.SUBSCRIPTION_READ),
        ("post", "/subscriptions", permissions.SUBSCRIPTION_WRITE),
        ("get", f"/subscriptions/{SOME_ID}", permissions.SUBSCRIPTION_READ),
        ("patch", f"/subscriptions/{SOME_ID}", permissions.SUBSCRIPTION_WRITE),
        ("post", f"/subscriptions/{SOME_ID}/pause", permissions.SUBSCRIPTION_WRITE),
        ("post", f"/subscriptions/{SOME_ID}/resume", permissions.SUBSCRIPTION_WRITE),
        ("post", f"/subscriptions/{SOME_ID}/cancel", permissions.SUBSCRIPTION_WRITE),
        ("post", f"/subscriptions/{SOME_ID}/renew", permissions.SUBSCRIPTION_WRITE),
        ("post", f"/subscriptions/{SOME_ID}/charges", permissions.SUBSCRIPTION_WRITE),
        ("delete", f"/subscriptions/{SOME_ID}/charges/{SOME_ID}", permissions.SUBSCRIPTION_WRITE),
        # Recurring bills (Money plan phase 5, P5-e).
        ("get", "/recurring-bills", permissions.BILL_READ),
        ("post", "/recurring-bills", permissions.BILL_WRITE),
        ("get", f"/recurring-bills/{SOME_ID}", permissions.BILL_READ),
        ("patch", f"/recurring-bills/{SOME_ID}", permissions.BILL_WRITE),
        ("post", f"/recurring-bills/{SOME_ID}/pause", permissions.BILL_WRITE),
        ("post", f"/recurring-bills/{SOME_ID}/resume", permissions.BILL_WRITE),
        ("post", f"/recurring-bills/{SOME_ID}/end", permissions.BILL_WRITE),
        ("post", f"/recurring-bills/{SOME_ID}/run", permissions.BILL_WRITE),
        # Financial statements & dashboard (Money plan phase 6).
        ("get", "/dashboard", permissions.BANK_READ),
        ("get", "/reports/profit-and-loss", permissions.LEDGER_READ),
        ("get", "/reports/balance-sheet", permissions.LEDGER_READ),
        ("get", f"/customers/{SOME_ID}/statement", permissions.INVOICE_READ),
        ("get", f"/customers/{SOME_ID}/statement.pdf", permissions.INVOICE_READ),
    ],
)
async def test_missing_permission_is_refused(client_as, method, path, required_permission):
    client = client_as()
    res = await client.request(method.upper(), f"{BASE}{path}", json={} if method in ("post", "patch", "put") else None)
    assert res.status_code == 403, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "PERMISSION_DENIED"
    assert detail["meta"]["required_permission"] == required_permission


async def test_reading_expenses_does_not_allow_recording_them(client_as):
    reader = client_as(permissions.EXPENSE_READ)
    assert (await reader.get(f"{BASE}/expenses")).status_code == 200
    assert (await reader.post(f"{BASE}/expenses", json={})).status_code == 403


async def test_every_code_is_in_identitys_catalog():
    catalog = (Path(__file__).resolve().parents[2] / "01_identity" / "services" / "permission_catalog.py").read_text()
    listed = set(re.findall(r'"((?:finance|revenue)\.[a-z_]+\.[a-z_]+)"', catalog))
    assert permissions.ALL <= listed
