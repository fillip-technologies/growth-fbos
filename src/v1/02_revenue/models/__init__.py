from database.base import Base
from models.account_plan import AccountPlan, AccountReview
from models.activity import Activity
from models.amc import (
    Amc,
    AmcCoveredItem,
    AmcDecline,
    AmcPlan,
    AmcPlanVersion,
    AmcSettingsItem,
    AmcUsageEntry,
    OfferingAmcOption,
)
from models.billing import BillingSchedule, BillingScheduleLine
from models.campaign import AdCampaign, AdCampaignDaily, AdCampaignImport, AdCampaignImportRow
from models.client import Client, ClientContact
from models.client_import import ClientImport, ClientImportRow
from models.client_service import ServiceCategory, ServiceProvider
from models.data_file_import import DataFileImport, DataFileImportPart
from models.contract import Contract, ContractPaymentTerm, ContractTerm
from models.deal import Deal
from models.document_tax import DocumentTaxLine
from models.finance_settings import BillingSettings, FinanceSettings
from models.invoice_series import InvoiceSeries
from models.lead import Lead, LeadEnrichment, LeadEvent
from models.letterhead import OrgLetterhead
from models.lead_import import LeadImport, LeadImportRow
from models.market_segment import MarketSegment
from models.offering import Offering
from models.opportunity import Opportunity
from models.outbox import Outbox
from models.prospect import (
    Prospect,
    ProspectCountryRule,
    ProspectCreditUse,
    ProspectDomainCandidate,
    ProspectDoNotContact,
    ProspectRun,
    ProspectSearch,
    ProspectProviderKey,
    ProspectSourceSetting,
)
from models.proposal import Proposal, ProposalEvent, ProposalItem
from models.quotation import NegotiationNote, Quotation, QuotationEvent, QuotationItem
from models.renewal import Renewal
from models.tender import Tender, TenderChecklistItem, TenderDocument, TenderEvent

__all__ = [
    "Base",
    # Commercial (CRM) models
    "Client",
    "ClientContact",
    "MarketSegment",
    "AccountPlan",
    "AccountReview",
    "ClientImport",
    "ClientImportRow",
    "DataFileImport",
    "DataFileImportPart",
    "ServiceCategory",
    "ServiceProvider",
    "AdCampaign",
    "AdCampaignDaily",
    "AdCampaignImport",
    "AdCampaignImportRow",
    "Lead",
    "OrgLetterhead",
    "LeadEvent",
    "LeadEnrichment",
    "LeadImport",
    "LeadImportRow",
    "Deal",
    "Prospect",
    "ProspectSearch",
    "ProspectCountryRule",
    "ProspectDoNotContact",
    "ProspectCreditUse",
    "ProspectRun",
    "ProspectProviderKey",
    "ProspectSourceSetting",
    "ProspectDomainCandidate",
    "Opportunity",
    "Outbox",
    "Offering",
    "Proposal",
    "ProposalItem",
    "ProposalEvent",
    "Quotation",
    "QuotationItem",
    "QuotationEvent",
    "NegotiationNote",
    "Contract",
    "ContractTerm",
    "ContractPaymentTerm",
    "Renewal",
    "Activity",
    # Billing plan and numbering models (invoices, payments, tax and collections moved to Money)
    "InvoiceSeries",
    "BillingSchedule",
    "BillingScheduleLine",
    "BillingSettings",
    "FinanceSettings",
    "DocumentTaxLine",
    # Tenders (M1)
    "Tender",
    "TenderChecklistItem",
    "TenderDocument",
    "TenderEvent",
    # AMC
    "AmcSettingsItem",
    "AmcPlan",
    "AmcPlanVersion",
    "OfferingAmcOption",
    "Amc",
    "AmcDecline",
    "AmcCoveredItem",
    "AmcUsageEntry",
]
