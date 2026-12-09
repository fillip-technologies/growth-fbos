from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8008
    debug: bool = False

    database_url: str = ""
    db_ssl: bool = False
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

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
