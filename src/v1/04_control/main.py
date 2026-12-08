from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
import httpx

from config import settings
from database.base import Base
from database.session import dispose_engine, engine
import models  # noqa: F401 — registers every ORM class on Base.metadata
from router import router
from services.identity_client import IdentityClient
from services.notification_client import notification_client


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        if settings.notifications_enabled:
            notification_client.start(communication_http, settings.internal_service_token)
        yield
        notification_client.stop()
        await notification_client.drain()
    await dispose_engine()


app = FastAPI(title="Control Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "control"}
