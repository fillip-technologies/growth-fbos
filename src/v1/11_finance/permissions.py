"""
Finance service permission codes, matching identity's catalog naming (`finance.<entity>.<action>`).

Finance holds the money that has no other home: operating expenses (rent, travel, marketing...)
and the company's investments and the income they bring. Hardware purchases stay in inventory
(Fixly), salaries in people, project costs in delivery and asset costs in assets.
"""

EXPENSE_READ = "finance.expense.read"
EXPENSE_WRITE = "finance.expense.write"
# Decide expenses waiting for approval (those above the organization's threshold).
EXPENSE_APPROVE = "finance.expense.approve"

INVESTMENT_READ = "finance.investment.read"
# Investments and the income entries recorded against them (interest, dividends, rent...).
INVESTMENT_WRITE = "finance.investment.write"

# Expense categories and the approval threshold.
SETUP_MANAGE = "finance.setup.manage"

# The business summary (CEO Command Center): expenses, other income, investments, cash, payables and profit.
SUMMARY_READ = "finance.summary.read"

# The ledger (Money plan phase 1): chart of accounts, journal entries, the general ledger, the trial
# balance, accounting periods and opening balances.
LEDGER_READ = "finance.ledger.read"
# Add and change accounts, set opening balances and the default bank or cash account.
LEDGER_MANAGE = "finance.ledger.manage"
# Make and reverse manual journal entries (an accountant's corrections).
JOURNAL_WRITE = "finance.journal.write"
# Approve or reject manual journals that wait (where the company requires approval).
JOURNAL_APPROVE = "finance.journal.approve"
# Close an accounting month (nothing dated in it can then change) and open it again with a reason.
PERIOD_CLOSE = "finance.period.close"
# Lock the books up to a day, or move that day back (with a reason). Administrators only.
PERIOD_LOCK = "finance.period.lock"

# Banking (Money plan phase 3): money accounts, statement imports, transactions, transfers, rules and reconciliation.
BANK_READ = "finance.bank.read"
BANK_WRITE = "finance.bank.write"
BANK_RECONCILE = "finance.bank.reconcile"

# Payables (Money plan phase 4): vendors, bills, vendor payments, advances, credits and statutory payments.
VENDOR_READ = "finance.vendor.read"
VENDOR_WRITE = "finance.vendor.write"
BILL_READ = "finance.bill.read"
BILL_WRITE = "finance.bill.write"
BILL_APPROVE = "finance.bill.approve"
BILL_PAY = "finance.bill.pay"
STATUTORY_WRITE = "finance.statutory.write"

# Recurring engine (Money plan phase 5): subscriptions, renewals, MRR and margin.
SUBSCRIPTION_READ = "finance.subscription.read"
SUBSCRIPTION_WRITE = "finance.subscription.write"

# Online payment gateways (Money plan phase 7): Razorpay keys, webhook secret, test connection.
GATEWAY_MANAGE = "finance.gateway.manage"

# Bringing payments in from a file of an earlier system (data import).
PAYMENT_IMPORT = "finance.payment.import"
# Bringing other project costs in from a file of an earlier system (data import).
EXPENSE_IMPORT = "finance.expense.import"

# --- Billing, moved from the CRM (Money plan phase 2). The codes keep their `revenue.*` names (P2-d):
# roles on live already hold them, and users never see code names.
INVOICE_READ = "revenue.invoice.read"
# Draft and issue invoices, proforma, credit and debit notes.
INVOICE_WRITE = "revenue.invoice.write"
# Writing off what a customer will not pay (no tax effect, unlike a credit note).
INVOICE_WRITE_OFF = "revenue.invoice.write_off"
PAYMENT_READ = "revenue.payment.read"
PAYMENT_WRITE = "revenue.payment.write"
COLLECTION_READ = "revenue.collection.read"
COLLECTION_WRITE = "revenue.collection.write"
# Tax setup: registrations, rates, rules, packs, numbering, billing settings and tax reports.
TAX_READ = "revenue.tax.read"
TAX_MANAGE = "revenue.tax.manage"
# TDS customers withheld: tracking it until it shows in Form 26AS and is claimed.
TDS_RECEIVABLE_READ = "revenue.tds_receivable.read"
TDS_RECEIVABLE_WRITE = "revenue.tds_receivable.write"
# A customer's tax profile is part of the customer record.
CLIENT_READ = "revenue.client.read"
CLIENT_WRITE = "revenue.client.write"

BILLING = frozenset([
    INVOICE_READ,
    INVOICE_WRITE,
    INVOICE_WRITE_OFF,
    PAYMENT_READ,
    PAYMENT_WRITE,
    COLLECTION_READ,
    COLLECTION_WRITE,
    TAX_READ,
    TAX_MANAGE,
    TDS_RECEIVABLE_READ,
    TDS_RECEIVABLE_WRITE,
    CLIENT_READ,
    CLIENT_WRITE,
])

ALL = frozenset([
    EXPENSE_READ,
    EXPENSE_WRITE,
    EXPENSE_APPROVE,
    INVESTMENT_READ,
    INVESTMENT_WRITE,
    SETUP_MANAGE,
    SUMMARY_READ,
    LEDGER_READ,
    LEDGER_MANAGE,
    JOURNAL_WRITE,
    JOURNAL_APPROVE,
    PERIOD_CLOSE,
    PERIOD_LOCK,
    BANK_READ,
    BANK_WRITE,
    BANK_RECONCILE,
    VENDOR_READ,
    VENDOR_WRITE,
    BILL_READ,
    BILL_WRITE,
    BILL_APPROVE,
    BILL_PAY,
    STATUTORY_WRITE,
    SUBSCRIPTION_READ,
    SUBSCRIPTION_WRITE,
    GATEWAY_MANAGE,
    PAYMENT_IMPORT,
    EXPENSE_IMPORT,
]) | BILLING
