import os
from pathlib import Path
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CURRENT_DIR = Path(__file__).resolve().parent

# Secrets published in this repository's examples: they sign nothing outside development.
KNOWN_DEFAULT_JWT_SECRETS = frozenset({"", "changeme", "fbos-local-secret-key-change-in-production"})
MIN_JWT_SECRET_LENGTH = 32

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_CURRENT_DIR / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8001
    debug: bool = False

    # JWT Authentication
    jwt_secret: str = "changeme"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15  # every access token; `expires_in` tells clients the same
    refresh_token_expire_days: int = 30
    mfa_token_expire_minutes: int = 5  # short-lived 5-minute MFA token

    # Password Hashing (Argon2id)
    argon2_time_cost: int = 2
    argon2_memory_cost: int = 19456  # 19 MiB
    argon2_parallelism: int = 1

    # Security & Lockout Policy
    lockout_threshold: int = 5  # 5 failed attempts
    lockout_window_minutes: int = 15  # within 15 minutes
    lockout_duration_minutes: int = 15  # locks account for 15 minutes

    # Shared secret other services send as X-FBOS-Internal-Token on /internal/* calls.
    # Empty is accepted only when app_env is "development".
    internal_service_token: str = ""
    # Live updates: the gateway is told which tables a transaction changed, so open pages read them
    # again. Empty: off.
    gateway_service_url: str = ""

    # Access changes are recorded in the audit trail through insight's /internal/audit-events (F3).
    # Off until switched on.
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://localhost:8008"

    # Rate Limiting
    auth_rate_limit_per_minute: int = 60
    # Proxies between the caller and Identity that append to X-Forwarded-For (Caddy, then the gateway).
    # The caller's address is the entry just before theirs; anything further left the caller wrote.
    trusted_proxy_count: int = 2

    # Access given by hand to someone whose roles come from their job in People is extra access: it must end,
    # at most this many days after it is given.
    extra_access_max_days: int = 90

    # Database
    database_url: str = ""
    db_ssl: bool = False
    # Identity has its own database user on the hosted MariaDB: at most 75 connections open
    # at once, and 500 new connections an hour (max_connections_per_hour). Every connection
    # is kept: with overflow, each burst of parallel calls opened extra connections and the
    # pool closed one on its way back (QueuePool keeps at most pool_size), so identity kept
    # reconnecting and ran out of the hourly allowance. A call beyond the pool waits up to
    # db_pool_timeout for a free connection instead.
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
    def _real_jwt_secret_outside_development(self) -> "Settings":
        # Anyone who knows the signing secret can mint tokens for any user: never run outside development
        # with a published default or a guessable value.
        weak = self.jwt_secret in KNOWN_DEFAULT_JWT_SECRETS or len(self.jwt_secret) < MIN_JWT_SECRET_LENGTH
        if self.app_env != "development" and weak:
            raise ValueError(
                f"JWT_SECRET must be a private random value of at least {MIN_JWT_SECRET_LENGTH} characters "
                "outside development (e.g. `python -c \"import secrets; print(secrets.token_urlsafe(48))\"`)"
            )
        return self

    @model_validator(mode="after")
    def _recycle_before_server_drops_connection(self) -> "Settings":
        if self.db_pool_recycle >= self.db_session_wait_timeout:
            raise ValueError(
                "DB_POOL_RECYCLE must be lower than DB_SESSION_WAIT_TIMEOUT: "
                "otherwise the server closes pooled connections before the pool retires them"
            )
        return self

    # Auth cache (services/auth_cache.py). Empty turns it off: every check reads the database.
    redis_url: str = ""

    # Delivery linked tasks outbox (T5-4).
    delivery_service_url: str = "http://localhost:8003"
    delivery_timeout_seconds: float = 10.0
    task_outbox_worker_enabled: bool = True
    task_outbox_interval_seconds: float = 5.0

    # Mail (SMTP)
    communication_service_url: str = ""
    communication_timeout_seconds: float = 45.0

    # Staff are told through communication's /internal/notifications (it decides channels and people from
    # the organization's notification settings). On unless NOTIFICATIONS_ENABLED=false.
    notifications_enabled: bool = True
    notification_timeout_seconds: float = 3.0
    mail_enabled: bool = False  # explicit opt-in so tests/dev never send real mail
    mail_mailer: str = "smtp"
    mail_host: str = ""
    mail_port: int = 587
    mail_encryption: str = "tls"
    mail_username: str = ""
    mail_password: str = ""
    mail_from_address: str = ""
    mail_from_name: str = "FBOS"
    # Base URL of the client-admin frontend. Every link in outgoing emails (activate
    # account, reset password, sign in) is built from it: change it here for staging/prod.
    client_admin_base_url: str = "http://localhost:5174"


settings = Settings()
