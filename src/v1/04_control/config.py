from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8004
    debug: bool = False

    database_url: str = ""
    db_ssl: bool = False
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    # Every request is authenticated by asking identity who the caller is.
    identity_service_url: str = "http://localhost:8001"
    # Shared secret sent as X-FBOS-Internal-Token on identity's /internal/* calls.
    internal_service_token: str = ""
    identity_timeout_seconds: float = 5.0

    # Approvers are told in-app when a request reaches them, through communication's
    # /internal/notifications. Off until switched on.
    notifications_enabled: bool = False
    notification_timeout_seconds: float = 3.0
    communication_service_url: str = "http://localhost:8006"

    # Decisions are recorded in the audit trail through insight's /internal/audit-events (F3).
    # Off until switched on.
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://localhost:8008"


settings = Settings()
