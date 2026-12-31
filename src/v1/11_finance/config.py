from functools import lru_cache
from typing import Optional

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8011
    debug: bool = False

    database_url: str = "mysql+aiomysql://root:fbos_root_password@db:3306/fbos_finance"
    db_ssl: bool = False
    # Each service has its own database user on the hosted MariaDB: at most 75 connections open
    # at once, and 500 new connections an hour (max_connections_per_hour). Every connection
    # is kept (no overflow): QueuePool keeps at most pool_size, so overflow connections got
    # closed after each burst and reopened on the next, using up the hourly allowance. A call
    # beyond the pool waits up to db_pool_timeout for a free connection instead.
    db_pool_size: int = 10
    db_max_overflow: int = 0
    db_pool_timeout: int = 30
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

    identity_service_url: str = "http://identity:8000"
    internal_service_token: str = ""
    # Live updates: the gateway is told which tables a transaction changed, so open pages read them
    # again. Empty: off.
    gateway_service_url: str = ""

    # Staff are told through communication's /internal/notifications (it decides channels and people from
    # the organization's notification settings). On unless NOTIFICATIONS_ENABLED=false.
    notifications_enabled: bool = True
    notification_timeout_seconds: float = 3.0
    # Also takes invoice and statement emails; empty turns both off.
    communication_service_url: str = "http://communication:8000"
    identity_timeout_seconds: float = 5.0
    # How long the organizations' fiscal year starts read from identity are reused (the ledger's periods).
    fiscal_year_cache_seconds: int = 600

    # Expenses over the approval threshold are approved through control's /internal/approvals
    # routes (gap plan C4.2).
    control_service_url: str = "http://control:8000"
    control_timeout_seconds: float = 5.0

    # Project names on expense report rows (best-effort lookup on delivery's internal route).
    delivery_service_url: str = "http://localhost:8003"
    delivery_timeout_seconds: float = 5.0

    # Billing reads customers, contracts, offerings and the letterhead from the CRM (revenue's internal routes).
    revenue_service_url: str = "http://revenue:8000"
    revenue_timeout_seconds: float = 5.0

    # Vendor copies are pushed to Assets and Revenue via the transactional outbox.
    assets_service_url: str = "http://assets:8000"
    assets_timeout_seconds: float = 5.0
    communication_timeout_seconds: float = 5.0
    # Invoice and statement emails (step 7.7) wait for the mail server's answer.
    mail_timeout_seconds: float = 30.0
    outbox_worker_enabled: bool = True
    outbox_interval_seconds: float = 5.0

    # Fernet key (urlsafe base64, 32 bytes) for encrypting stored payment gateway secrets.
    field_encryption_key: str = ""

    # Razorpay API connection (Money plan phase 7, step 7.1).
    razorpay_api_base_url: str = "https://api.razorpay.com"
    razorpay_timeout_seconds: float = 10.0

    # Customer portal (step 7.6): links point to <portal_base_url>/<token> (the console's public /pay page).
    portal_base_url: str = "http://localhost:5174/pay"

    # Recurring billing and renewal reminder loop (Money plan phase 5, step 5.4).
    # Off unless set (dev and live share databases).
    recurring_interval_seconds: Optional[int] = None
    # Razorpay webhook inbox worker (Money plan phase 7, step 7.5).
    # Off unless set (dev and live share databases).
    webhook_interval_seconds: Optional[int] = None
    # Payment reminder emails (Money plan phase 7, step 7.8). Off unless set (dev and live share databases).
    reminder_interval_seconds: Optional[int] = None

    # Tax packs (finance/packs) an organization's tax configuration starts from, applied the
    # first time it uses billing. Later pack versions are reviewed and applied by its admins.
    default_tax_packs: str = "core,in_gst,in_itd"

    @property
    def default_tax_pack_codes(self) -> list[str]:
        return [code.strip() for code in self.default_tax_packs.split(",") if code.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
