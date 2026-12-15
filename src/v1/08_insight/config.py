from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8008
    debug: bool = False

    database_url: str = ""
    db_ssl: bool = False
    # The database user is shared by every service (75 connections in all on the hosted
    # MariaDB), so pools stay small; kept connections make up for it.
    db_pool_size: int = 5
    db_max_overflow: int = 5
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

    identity_service_url: str = "http://identity:8000"
    internal_service_token: str = ""
    identity_timeout_seconds: float = 5.0

    # Background report builder worker (off by default and in tests; enabled where reports run).
    report_worker_enabled: bool = False
    report_worker_interval_seconds: float = 5.0
    report_row_cap: int = 50_000

    # Internal service URLs used by the report worker (and M12 forecasting).
    documents_service_url: str = "http://localhost:8005"
    revenue_service_url: str = "http://localhost:8002"
    delivery_service_url: str = "http://localhost:8003"
    people_service_url: str = "http://localhost:8010"
    finance_service_url: str = "http://localhost:8011"
    service_timeout_seconds: float = 30.0


settings = Settings()
