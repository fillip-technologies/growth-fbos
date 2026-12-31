from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8003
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

    # A workflow stage's required documents (B6) are checked with the documents service's
    # /internal/subject-documents. Unreachable: such a stage can't be left (never passed unchecked).
    documents_service_url: str = "http://localhost:8005"
    documents_timeout_seconds: float = 5.0

    # Notifications about tasks go to the communication service's /internal/notifications,
    # sent by the background worker (services/outbox_worker.py) from the outbox.
    communication_service_url: str = ""
    notification_timeout_seconds: float = 5.0
    # Finished sales tasks go to revenue's /internal/activities (the `revenue_activities`
    # setting), sent by the same worker. Empty: they wait in the outbox.
    revenue_service_url: str = ""
    # People (HR) /internal/positions/{id}/holders lookup for position-based task assignment.
    people_service_url: str = ""
    # Peer services notified when a task or project is deleted by a client admin.
    control_service_url: str = "http://control:8000"
    management_service_url: str = "http://management:8000"
    assets_service_url: str = "http://assets:8000"
    finance_service_url: str = "http://finance:8000"
    cleanup_timeout_seconds: float = 5.0
    # Deletions are recorded in the audit trail through insight's /internal/audit-events (F3).
    audit_enabled: bool = False
    audit_timeout_seconds: float = 3.0
    insight_service_url: str = "http://insight:8000"
    # Seconds between the worker's runs; 0 = off. Every environment shares the database, so
    # only the live server turns it on (docker-compose.aapanel.yml): one worker sends each event.
    worker_interval_seconds: int = 0

    @property
    def worker_enabled(self) -> bool:
        return self.worker_interval_seconds > 0 and bool(self.communication_service_url)


settings = Settings()
