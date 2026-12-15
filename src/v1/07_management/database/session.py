from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from config import settings


def _build_connect_args() -> dict:
    if settings.database_url.startswith("sqlite"):
        return {}
    # Outlive the hosted database's 20 s idle timeout (see config.db_session_wait_timeout).
    connect_args: dict = {"init_command": f"SET SESSION wait_timeout={settings.db_session_wait_timeout}"}
    if settings.db_ssl:
        connect_args["ssl"] = True
    return connect_args


def _build_engine():
    if settings.database_url.startswith("sqlite"):
        return create_async_engine(
            settings.database_url,
            connect_args=_build_connect_args(),
            echo=settings.debug,
        )
    return create_async_engine(
        settings.database_url,
        connect_args=_build_connect_args(),
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_pre_ping=settings.db_pool_pre_ping,
        pool_recycle=settings.db_pool_recycle,
        echo=settings.debug,
    )


engine = _build_engine()


async def dispose_engine() -> None:
    await engine.dispose()


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
