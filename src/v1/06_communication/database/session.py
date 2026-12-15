import ssl
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from config import settings


def _is_sqlite() -> bool:
    return settings.database_url.startswith("sqlite")


def _build_connect_args() -> dict:
    if _is_sqlite():
        return {}
    # Outlive the hosted database's 20 s idle timeout (see config.db_session_wait_timeout).
    connect_args: dict = {"init_command": f"SET SESSION wait_timeout={settings.db_session_wait_timeout}"}
    if settings.db_ssl:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        connect_args["ssl"] = ssl_ctx
    return connect_args


def _build_engine() -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_pre_ping=settings.db_pool_pre_ping,
        pool_recycle=settings.db_pool_recycle,
        echo=settings.debug,
        connect_args=_build_connect_args(),
    )


engine = _build_engine()

_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    async with _session_factory() as session:
        yield session


async def dispose_engine() -> None:
    await engine.dispose()
