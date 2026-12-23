from fastapi import APIRouter

from routes.banking import router as banking_router
from routes.bills import router as bills_router
from routes.billing_settings import router as billing_settings_router
from routes.categories import router as categories_router
from routes.client_tax_profiles import router as client_tax_profiles_router
from routes.collections import router as collections_router
from routes.customer_emails import router as customer_emails_router
from routes.dashboard import router as dashboard_router
from routes.expenses import router as expenses_router
from routes.income import router as income_router
from routes.internal import router as internal_router
from routes.internal_billing import router as internal_billing_router
from routes.investments import router as investments_router
from routes.invoices import router as invoices_router
from routes.ledger import router as ledger_router
from routes.expense_imports import router as expense_imports_router
from routes.payment_imports import router as payment_imports_router
from routes.payments import router as payments_router
from routes.portal import public_router as portal_public_router
from routes.portal import staff_router as portal_staff_router
from routes.receivables import router as receivables_router
from routes.recurring_bills import router as recurring_bills_router
from routes.reports import router as reports_router
from routes.settings import router as settings_router
from routes.statements import router as statements_router
from routes.statutory_payments import router as statutory_payments_router
from routes.subscriptions import router as subscriptions_router
from routes.summaries import router as summaries_router
from routes.tax import router as tax_router
from routes.tax_filing import router as tax_filing_router
from routes.exports import router as exports_router
from routes.deferred_income import router as deferred_income_router
from routes.fixed_assets import router as fixed_assets_router
from routes.tax_registrations import router as tax_registrations_router
from routes.vendor_payments import router as vendor_payments_router
from routes.vendors import router as vendors_router
from routes.webhooks import router as webhooks_router

core_router = APIRouter()
core_router.include_router(categories_router)
core_router.include_router(expenses_router)
core_router.include_router(investments_router)
core_router.include_router(income_router)
core_router.include_router(settings_router)
core_router.include_router(summaries_router)
core_router.include_router(dashboard_router)
core_router.include_router(ledger_router)
core_router.include_router(reports_router)
core_router.include_router(banking_router)
core_router.include_router(vendors_router)
core_router.include_router(bills_router)
core_router.include_router(recurring_bills_router)
core_router.include_router(vendor_payments_router)
core_router.include_router(statutory_payments_router)
core_router.include_router(subscriptions_router)
# Billing (moved from the CRM, Money plan phase 2).
core_router.include_router(invoices_router)
core_router.include_router(payment_imports_router)
core_router.include_router(expense_imports_router)
core_router.include_router(payments_router)
core_router.include_router(collections_router)
core_router.include_router(receivables_router)
core_router.include_router(statements_router)
core_router.include_router(portal_staff_router)
core_router.include_router(customer_emails_router)
# Public customer portal (no login; the token decides company and customer).
core_router.include_router(portal_public_router)
core_router.include_router(tax_router)
core_router.include_router(tax_filing_router)
core_router.include_router(exports_router)
core_router.include_router(deferred_income_router)
core_router.include_router(fixed_assets_router)
core_router.include_router(tax_registrations_router)
core_router.include_router(billing_settings_router)
core_router.include_router(client_tax_profiles_router)
core_router.include_router(webhooks_router)
core_router.include_router(internal_router)
core_router.include_router(internal_billing_router)

# Mounted at both /v1 and the documented /api/finance/v1, like every other service.
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/finance/v1")
