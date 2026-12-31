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
    port: int = 8009
    debug: bool = False

    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"

    database_url: str = "mysql+aiomysql://root:fbos_root_password@db:3306/fbos_assets"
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
    identity_timeout_seconds: float = 5.0

    delivery_service_url: str = "http://localhost:8003"
    revenue_service_url: str = "http://localhost:8002"
    lookup_timeout_seconds: float = 5.0
    control_service_url: str = "http://localhost:8004"
    documents_service_url: str = "http://localhost:8005"
    communication_service_url: str = "http://localhost:8006"

    # Secrets vault encryption & rate limiting
    # Comma-separated Fernet keys; the first is the primary, others decrypt old wraps during rotation.
    vault_master_keys: str = ""
    vault_reveal_limit: int = 30
    vault_reveal_window_minutes: int = 10

    # Notifications go to the communication service's /internal/notifications; its settings decide
    # who gets what. On unless NOTIFICATIONS_ENABLED=false.
    notifications_enabled: bool = True
    notification_timeout_seconds: float = 3.0

    # Vault mutations and reveals go in the audit trail through insight's /internal/audit-events.
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://localhost:8008"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
