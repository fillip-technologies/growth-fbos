from functools import lru_cache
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
    port: int = 8010
    debug: bool = False

    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"

    database_url: str = "mysql+aiomysql://root:fbos_root_password@db:3306/fbos_people"
    db_ssl: bool = False
    # Each service has its own database user on the hosted MariaDB: at most 75 connections open
    # at once, and 500 new connections an hour (max_connections_per_hour). Every connection
    # is kept (no overflow): QueuePool keeps at most pool_size, so overflow connections got
    # closed after each burst and reopened on the next, using up the hourly allowance. A call
    # beyond the pool waits up to db_pool_timeout for a free connection instead.
    db_pool_size: int = 15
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

    # Fernet key (urlsafe base64, 32 bytes) that encrypts ID and bank account numbers. While it is
    # empty or invalid the service still runs; only saving or revealing those numbers answers 503.
    field_encryption_key: str = ""

    # Approved role changes take effect on their date; this worker applies the ones that are due.
    # Run it on one server only (it is off by default).
    role_change_worker_enabled: bool = False
    role_change_worker_interval_seconds: int = 900
    # A role-change approval nobody has decided after this many days opens to anyone who may approve role changes.
    role_change_escalation_days: int = 3

    # Most posts (jobs) one person may hold at the same time, primary included.
    max_posts_per_worker: int = 3

    # Tells Identity what People declares (placement, access from the job, leavers). Off by default: the
    # changes are queued either way and delivered once it is on. Run on one server only.
    identity_sync_enabled: bool = False
    # Automatically create employee records for active employee logins that do not have one yet.
    auto_employee_from_login: bool = True
    identity_sync_batch_size: int = 50
    # The drift check compares both sides for each linked employee at most this often.
    identity_drift_check_interval_hours: int = 24

    # An employee's designation is their role in Identity: it is looked up again when a list or a profile is
    # opened, at most this often per person (and by the background worker).
    designation_refresh_minutes: int = 5

    # Notifications go to the communication service's /internal/notifications; its settings decide
    # who gets what. On unless NOTIFICATIONS_ENABLED=false.
    notifications_enabled: bool = True
    notification_timeout_seconds: float = 3.0

    # Payroll runs, bank and ID details seen or changed go in the audit trail through insight's
    # /internal/audit-events (F3). Off until switched on.
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://localhost:8008"

    # Money with no currency of its own (a settlement for an employee without a salary) is in this one.
    default_currency: str = "INR"
    # The time zone used when identity can't say an organization's (attendance dates and lateness).
    default_timezone: str = "Asia/Kolkata"
    timezone_cache_seconds: int = 600

    identity_service_url: str = "http://identity:8000"
    internal_service_token: str = ""
    # Live updates: the gateway is told which tables a transaction changed, so open pages read them
    # again. Empty: off.
    gateway_service_url: str = ""
    identity_timeout_seconds: float = 5.0

    assets_service_url: str = "http://localhost:8009"
    delivery_service_url: str = "http://localhost:8003"
    delivery_timeout_seconds: float = 10.0
    task_outbox_worker_enabled: bool = True
    task_outbox_interval_seconds: float = 5.0
    # Leave is approved through control's /internal/approvals routes (gap plan C4.3).
    control_service_url: str = "http://localhost:8004"
    control_timeout_seconds: float = 5.0
    documents_service_url: str = "http://localhost:8005"
    documents_timeout_seconds: float = 5.0
    communication_service_url: str = "http://localhost:8006"
    # Appraisal cycles read people's approved KPI targets from Management (gaps plan AP2).
    management_service_url: str = "http://localhost:8007"
    management_timeout_seconds: float = 5.0
    # Disbursed payroll runs are posted to Money's /internal/payroll-postings (Money plan step 4.11).
    finance_service_url: str = "http://localhost:8011"
    finance_timeout_seconds: float = 5.0
    # HR letters print the company letterhead, kept by the CRM (revenue's /internal/letterhead/images).
    revenue_service_url: str = "http://localhost:8002"
    revenue_timeout_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
