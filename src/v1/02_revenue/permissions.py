"""
Permission codes for revenue's tax and billing-setup routes (older revenue routes name their
codes inline). Every code here is also in identity's catalog
(`src/v1/01_identity/services/permission_catalog.py`).
"""

# Tax setup: registrations, rates, rules, packs, numbering, finance settings and tax reports.
TAX_READ = "revenue.tax.read"
TAX_MANAGE = "revenue.tax.manage"

# Contract billing schedules: what is due, milestones reached, billing a line.
BILLING_SCHEDULE_READ = "revenue.billing_schedule.read"
BILLING_SCHEDULE_WRITE = "revenue.billing_schedule.write"

# Writing off what a customer will not pay (no tax effect, unlike a credit note).
INVOICE_WRITE_OFF = "revenue.invoice.write_off"

# TDS customers withheld: tracking it until it shows in Form 26AS and is claimed.
TDS_RECEIVABLE_READ = "revenue.tds_receivable.read"
TDS_RECEIVABLE_WRITE = "revenue.tds_receivable.write"

# Existing codes the new routes reuse.
CLIENT_READ = "revenue.client.read"
CLIENT_WRITE = "revenue.client.write"
CLIENT_IMPORT = "revenue.client.import"

# The business summary (CEO Command Center): revenue, receivables, pipeline, AMC, totals only.
SUMMARY_READ = "revenue.summary.read"

# Leads: everyone with read sees every lead; write lets someone claim a lead and work the ones
# they handle (calls, qualify, disqualify, pass it on); assign is for sales managers: hand any
# lead to anyone and work any lead.
LEAD_READ = "revenue.lead.read"
LEAD_WRITE = "revenue.lead.write"
LEAD_ASSIGN = "revenue.lead.assign"
# Importing leads from a CSV file of an earlier system (administrators).
LEAD_IMPORT = "revenue.lead.import"

# Opportunities, and the proposals and quotations on them.
OPPORTUNITY_READ = "revenue.opportunity.read"
OPPORTUNITY_WRITE = "revenue.opportunity.write"

# Tenders and bids (M1).
TENDER_READ = "revenue.tender.read"
TENDER_WRITE = "revenue.tender.write"

# Marketing / Ads campaigns (W3 / AD-1).
CAMPAIGN_READ = "revenue.campaign.read"
CAMPAIGN_MANAGE = "revenue.campaign.manage"

# AMC (Annual Maintenance Contracts): settings, plans, customer AMCs, usage and declines.
AMC_READ = "revenue.amc.read"
AMC_WRITE = "revenue.amc.write"
AMC_PLAN_MANAGE = "revenue.amc_plan.manage"

# Key accounts and market segments.
KEY_ACCOUNT_MANAGE = "revenue.key_account.manage"
MARKET_SEGMENT_MANAGE = "revenue.market_segment.manage"

# One file that holds several kinds of data (customers, projects, payments, team cost, other costs): the record of it
# is open to anyone who may import any one of the kinds. Each part needs its own owning service's import permission.
# These are the codes of the other services (all in identity's catalog); revenue only checks them for the caller.
DELIVERY_WORK_UNIT_IMPORT = "delivery.work_unit.import"
FINANCE_PAYMENT_IMPORT = "finance.payment.import"
FINANCE_EXPENSE_IMPORT = "finance.expense.import"

# Prospects (new businesses found through Apollo, company registries and new domains). Open to every
# company; each uses its own provider keys (manage: save or remove them).
# read: see prospects, saved searches, rules and credit use. write: save, shortlist, reject,
# assign, search Apollo, add a prospect as a lead. spend_credits: reveal a person's email (costs an
# Apollo credit), find a lead's contact, and enrich leads. reveal_mobile: reveal a mobile (up to 9 credits; sales
# managers). manage: country rules, and removing a do-not-contact entry.
PROSPECT_READ = "revenue.prospect.read"
PROSPECT_WRITE = "revenue.prospect.write"
PROSPECT_SPEND_CREDITS = "revenue.prospect.spend_credits"
PROSPECT_REVEAL_MOBILE = "revenue.prospect.reveal_mobile"
PROSPECT_MANAGE = "revenue.prospect.manage"
