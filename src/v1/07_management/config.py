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
    port: int = 8007
    debug: bool = False

    database_url: str = "mysql+aiomysql://root:password@localhost:3306/management_db"
    db_ssl: bool = False
    # Each service has its own database user on the hosted MariaDB: at most 75 connections open
    # at once, and 500 new connections an hour (max_connections_per_hour). Every connection
    # is kept (no overflow): QueuePool keeps at most pool_size, so overflow connections got
    # closed after each burst and reopened on the next, using up the hourly allowance. A call
    # beyond the pool waits up to db_pool_timeout for a free connection instead.
    db_pool_size: int = 10
    db_max_overflow: int = 0
    db_pool_timeout: int = 30
    # The hosted MariaDB drops connections idle for 20 s. Each connection raises its own
    # idle timeout to this value so the pool can keep it instead of handing out a dead one.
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

    # Who is calling is decided by identity (services/identity_client.py), never by caller headers.
    identity_service_url: str = "http://identity:8000"
    internal_service_token: str = ""
    identity_timeout_seconds: float = 5.0

    # Targets and budgets are approved through control's approval requests.
    control_service_url: str = "http://control:8000"
    control_timeout_seconds: float = 5.0

    # Read-only aggregates pulled for the capacity ledger and utilization. Until those services serve the
    # endpoints (services/source_clients.py), absences and recorded effort are simply not counted.
    people_service_url: str = "http://people:8000"
    delivery_service_url: str = "http://delivery:8000"
    revenue_service_url: str = "http://revenue:8000"
    # Money (the finance service) keeps invoices: revenue actuals come from it (Money plan phase 2).
    finance_service_url: str = "http://finance:8000"
    source_timeout_seconds: float = 5.0

    # Documents stores approved meeting minutes PDFs.
    documents_service_url: str = "http://documents:8000"
    documents_timeout_seconds: float = 10.0

    # Communication sends in-app notifications and minutes emails.
    communication_service_url: str = "http://communication:8000"
    communication_timeout_seconds: float = 5.0

    # Organization time zone fallback when Identity cannot answer (same default as Identity).
    default_timezone: str = "Asia/Kolkata"
    timezone_cache_seconds: int = 600

    # Rebuilds the capacity ledger (resource x day) in the background. Run it on ONE server only.
    capacity_worker_enabled: bool = False
    capacity_worker_interval_seconds: int = 3600
    capacity_window_past_days: int = 14
    capacity_window_future_days: int = 120

    # Mirrors Revenue's issued documents (net of tax) into each budget's "revenue" line, once a day,
    # over every open fiscal year (documents can be backdated). ONE server only.
    revenue_pull_enabled: bool = False
    revenue_pull_interval_seconds: int = 86400

    # Mirrors Delivery cost entries into approved project-scoped Management budgets (C7). ONE server only.
    delivery_cost_pull_enabled: bool = False
    delivery_cost_pull_interval_seconds: int = 86400


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
