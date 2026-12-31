from typing import Optional
import uuid

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8002
    debug: bool = False

    database_url: str = ""
    db_ssl: bool = False
    # Each service has its own database user on the hosted MariaDB: at most 75 connections open
    # at once, and 500 new connections an hour (max_connections_per_hour). Every connection
    # is kept (no overflow): QueuePool keeps at most pool_size, so overflow connections got
    # closed after each burst and reopened on the next, using up the hourly allowance. A call
    # beyond the pool waits up to db_pool_timeout for a free connection instead.
    db_pool_size: int = 15
    db_max_overflow: int = 0
    db_pool_timeout: int = 30
    # The hosted MariaDB drops connections idle for 20 s. Each connection raises its own
    # idle timeout to this value so the pool can keep it for minutes instead of paying a
    # ~1 s reconnect to the remote server after every pause.
    db_session_wait_timeout: int = 3600
    db_pool_recycle: int = 3300  # must stay below db_session_wait_timeout
    db_pool_pre_ping: bool = True

    @model_validator(mode="after")
    def _recycle_before_server_drops_connection(self) -> "Settings":
        if self.db_pool_recycle >= self.db_session_wait_timeout:
            raise ValueError(
                "DB_POOL_RECYCLE must be lower than DB_SESSION_WAIT_TIMEOUT: "
                "otherwise the server closes pooled connections before the pool retires them"
            )
        return self

    # Every request is authenticated by asking identity who the caller is.
    identity_service_url: str = "http://localhost:8001"
    # Shared secret sent as X-FBOS-Internal-Token on identity's /internal/* calls.
    internal_service_token: str = ""
    # Live updates: the gateway is told which tables a transaction changed, so open pages read them
    # again. Empty: off.
    gateway_service_url: str = ""
    identity_timeout_seconds: float = 5.0
    # How long the organizations' fiscal year starts read from identity are reused.
    fiscal_year_cache_seconds: int = 600

    # Documents stores the files attached to quotations and contracts.
    documents_service_url: str = "http://localhost:8005"
    documents_timeout_seconds: float = 10.0

    # Delivery keeps the tasks behind logged calls (/internal/tasks) and automatic tasks.
    delivery_service_url: str = "http://localhost:8003"
    delivery_timeout_seconds: float = 10.0
    task_outbox_worker_enabled: bool = True
    task_outbox_interval_seconds: float = 5.0

    # Quotation discounts are approved through the control service (gap plan C4.4): its
    # /internal/approvals routes, with the internal token.
    control_service_url: str = "http://localhost:8004"
    # Money (the finance service): invoices, payments and the tax setup live there (Money plan phase 2).
    finance_service_url: str = "http://localhost:8011"
    finance_timeout_seconds: float = 10.0
    control_timeout_seconds: float = 5.0

    # Peer services notified when a lead or customer is deleted by a client admin.
    management_service_url: str = "http://management:8000"
    assets_service_url: str = "http://assets:8000"
    cleanup_timeout_seconds: float = 5.0
    # Deletions are recorded in the audit trail through insight's /internal/audit-events (F3).
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://insight:8000"

    # In-app notifications (lead assigned, quotation approved...) go to the communication
    # service's /internal/notifications. Empty turns them off.
    communication_service_url: str = ""
    notification_timeout_seconds: float = 3.0
    # Emails to customers (a quotation and its files) are sent by communication too, but
    # synchronously: the person sending waits for the mail server's answer.
    mail_timeout_seconds: float = 60.0
    # Files attached to one email, before encoding (mail servers cap a message near 25 MB).
    email_attachments_max_bytes: int = 18 * 1024 * 1024

    # Enquiries from the company website become leads of one organization, and their status
    # changes go back to the website. The key alone turns on sending status changes back.
    # Importing also needs an interval above 0 and must run in exactly one process (nothing
    # in the database stops two importers duplicating leads, and every environment shares
    # the database), so only the live server sets it, and it runs a single uvicorn worker.
    website_leads_url: str = "https://filliptechnologies.com/api/integrations/leads"
    website_leads_api_key: str = ""
    # Imported leads arrive unclaimed (WEBSITE_LEADS_OWNER_USER_ID is no longer read).
    website_leads_organization_id: Optional[uuid.UUID] = None
    website_leads_import_interval_seconds: int = 0
    website_leads_timeout_seconds: float = 15.0

    # Prospecting (Apollo, registries, new domains) is open to every company; each saves its own Apollo,
    # OpenCorporates and Companies House key in Prospecting setup, encrypted with FIELD_ENCRYPTION_KEY below.
    # No key is read from the server's settings: one company must never spend another's credits.
    apollo_base_url: str = "https://api.apollo.io"
    # Defaults of the monthly limits a company may change in its setup: Apollo credits (revealed emails and
    # mobiles) and OpenCorporates calls per calendar month (India time).
    apollo_default_monthly_credit_limit: int = 1000
    opencorporates_default_monthly_call_limit: int = 500
    apollo_timeout_seconds: float = 20.0
    # Fernet key (urlsafe base64, 32 bytes) that encrypts the companies' saved provider keys. Without a valid
    # one, saving a key answers 503 ENCRYPTION_UNAVAILABLE and saved keys count as not usable.
    field_encryption_key: str = ""

    # New companies and new domains (the prospect runs). Everything is off until the interval is above 0
    # and a company switches a source on in its Prospecting setup; the loop then goes through every company
    # with a source on, this many at a time. Dev and live share the database, so set the interval only
    # where the live service runs, and run one uvicorn worker per server (a second server is safe:
    # a run is claimed through the database).
    prospect_run_interval_seconds: int = 0
    prospect_run_organizations_at_once: int = 3
    # A first run looks back this many days; later runs start this many days before where the last one
    # ended, to catch registrations that reach the registry late.
    prospect_run_lookback_days: int = 7
    prospect_run_overlap_days: int = 3
    # A run still "running" after this long without progress belongs to a dead process and is taken over.
    prospect_run_stale_minutes: int = 30
    # OpenCorporates (paid; the main company source). The token can only travel as a query parameter, so
    # services/company_sources.py keeps it out of httpx's request log. The limits count every call
    # before it is made; the plan's own limits are the ones that really bill.
    opencorporates_base_url: str = "https://api.opencorporates.com/v0.4"
    opencorporates_daily_call_limit: int = 200
    opencorporates_timeout_seconds: float = 30.0
    # UK Companies House (free, official): the key is the user name of HTTP basic auth.
    companies_house_base_url: str = "https://api.company-information.service.gov.uk"
    companies_house_timeout_seconds: float = 30.0
    # Colorado's open business register (free, no key; an app token only raises Socrata's rate limit).
    colorado_base_url: str = "https://data.colorado.gov"
    colorado_app_token: str = ""
    colorado_timeout_seconds: float = 30.0
    # New domains: https://newreg.in/api/v1/recent lists only the latest names, so it is polled on its
    # own interval (0 = off; at least 60 seconds). No usage terms were found for newreg.in: ask its
    # owner before relying on it.
    prospect_domain_poll_seconds: int = 0
    newreg_base_url: str = "https://newreg.in"
    newreg_timeout_seconds: float = 20.0
    # A domain's website is read this long after it was detected (many are not live at first).
    prospect_domain_check_delay_days: int = 7
    # Per company, and in total over all companies on this server (shared out fairly between them).
    prospect_domain_check_daily_cap: int = 500
    prospect_domain_check_total_daily_cap: int = 2000
    prospect_domain_check_concurrency: int = 3
    # An unreachable site is tried again on later days; after this many tries it is dropped.
    prospect_domain_max_attempts: int = 3
    # Checked and dropped domains are deleted after this many days, and prospects a run made that nobody
    # touched after the second number (0 = never delete).
    prospect_candidate_retention_days: int = 60
    # Candidates still waiting this many days after they were detected are deleted (0 = never): when the
    # feed brings more than the daily check cap, the backlog would otherwise grow without end.
    prospect_waiting_retention_days: int = 30
    prospect_untouched_retention_days: int = 180
    # The website reader: what it announces itself as (no personal data), and its limits.
    prospect_reader_user_agent: str = "FBOSProspectReader/1.0"
    prospect_reader_total_seconds: float = 20.0
    prospect_reader_max_bytes: int = 1_000_000

    # Reminders to a client's owner when one of the client's outside services (hosting, insurance...)
    # renews within this many days. 0 turns them off. They need notifications on
    # (COMMUNICATION_SERVICE_URL) and are checked every interval; each renewal date is reminded once.
    service_renewal_reminder_days: int = 0
    service_renewal_reminder_interval_seconds: int = 21600

    # How often contracts' recurring fees get their next billing lines made ahead. 0 (the default)
    # turns it off; set it only where the live service runs (dev shares the live database).
    recurring_billing_interval_seconds: int = 0
    # Daily AMC lifecycle & renewal sweep (scheduled->active, active->expiring+renewal/quote, expiring->expired).
    amc_renewal_interval_seconds: int = 3600

    # Tax packs (finance/packs) an organization's tax configuration starts from, applied the
    # first time it uses billing. Later pack versions are reviewed and applied by its admins.
    default_tax_packs: str = "core,in_gst,in_itd"

    @property
    def default_tax_pack_codes(self) -> list[str]:
        return [code.strip() for code in self.default_tax_packs.split(",") if code.strip()]

    @field_validator("website_leads_organization_id", mode="before")
    @classmethod
    def _blank_id_is_unset(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def prospect_runs_enabled(self) -> bool:
        return self.prospect_run_interval_seconds > 0

    @property
    def prospect_domain_polling_enabled(self) -> bool:
        return self.prospect_domain_poll_seconds > 0

    @property
    def domain_poll_interval_seconds(self) -> int:
        """newreg.in is polled no more often than once a minute."""
        return max(60, self.prospect_domain_poll_seconds)

    @property
    def service_renewal_reminders_enabled(self) -> bool:
        return bool(
            self.communication_service_url
            and self.service_renewal_reminder_days > 0
            and self.service_renewal_reminder_interval_seconds > 0
        )

    @property
    def website_leads_import_enabled(self) -> bool:
        return bool(
            self.website_leads_api_key
            and self.website_leads_organization_id
            and self.website_leads_import_interval_seconds > 0
        )


settings = Settings()
