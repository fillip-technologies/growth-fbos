from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8006
    debug: bool = False

    database_url: str = ""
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

    # Every request is authenticated by asking identity who the caller is.
    identity_service_url: str = "http://localhost:8001"
    # Shared secret: sent as X-FBOS-Internal-Token on identity's /internal/* calls, and
    # required from other services on this service's own /internal/* endpoints.
    internal_service_token: str = ""
    # Live updates: the gateway is told which tables a transaction changed, so open pages read them
    # again. Empty: off.
    gateway_service_url: str = ""
    identity_timeout_seconds: float = 5.0

    # Mail (SMTP)
    mail_mailer: str = "smtp"
    mail_host: str = ""
    mail_port: int = 587
    mail_encryption: str = "tls"
    mail_username: str = ""
    mail_password: str = ""
    mail_from_address: str = ""
    mail_from_name: str = "FBOS"

    # Changes to the notification settings go in the audit trail through insight's
    # /internal/audit-events. On unless AUDIT_ENABLED=false.
    audit_enabled: bool = True
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://insight:8000"

    # Announcements ask People how many active workers have no login, and store files in Documents.
    people_service_url: str = "http://localhost:8010"
    people_timeout_seconds: float = 5.0
    documents_service_url: str = "http://localhost:8005"
    documents_timeout_seconds: float = 10.0
    # Company local time zone fallback when Identity cannot answer /internal/organizations.
    default_timezone: str = "Asia/Kolkata"
    timezone_cache_seconds: int = 600

    # The channel worker sends pending deliveries (email, SMS, WhatsApp, webhook) every this many
    # seconds. 0 = off. Every environment shares one database, so only the live server turns it
    # on: a worker on each developer's machine would send everyone's messages several times over.
    channel_worker_interval_seconds: int = 0

    # Fernet key (urlsafe base64, 32 bytes) for encrypting stored SMTP account passwords.
    field_encryption_key: str = ""


settings = Settings()
