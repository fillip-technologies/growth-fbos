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
    port: int = 8011
    debug: bool = False

    database_url: str = "mysql+aiomysql://root:fbos_root_password@db:3306/fbos_finance"
    db_ssl: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 5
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
    identity_timeout_seconds: float = 5.0

    # Expenses over the approval threshold are approved through control's /internal/approvals
    # routes (gap plan C4.2).
    control_service_url: str = "http://control:8000"
    control_timeout_seconds: float = 5.0

    # Project names on expense report rows (best-effort lookup on delivery's internal route).
    delivery_service_url: str = "http://localhost:8003"
    delivery_timeout_seconds: float = 5.0


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
