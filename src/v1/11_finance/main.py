from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
import httpx

import models  # noqa: F401 — registers every ORM class on Base.metadata
from config import settings
from database.session import dispose_engine
from router import router
from services.control_client import ControlClient
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient
from services.notification_client import notification_client


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Tables come from Alembic (start.sh runs `alembic upgrade head` before the app starts).
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.control_service_url, timeout=settings.control_timeout_seconds
    ) as control_http, httpx.AsyncClient(
        base_url=settings.delivery_service_url, timeout=settings.delivery_timeout_seconds
    ) as delivery_http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http:
        if settings.notifications_enabled:
            notification_client.start(communication_http, settings.internal_service_token)
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        app.state.control_client = ControlClient(control_http, settings.internal_service_token)
        app.state.delivery_client = DeliveryClient(delivery_http, settings.internal_service_token)
        try:
            yield
        finally:
            notification_client.stop()
            await notification_client.drain()
    await dispose_engine()


app = FastAPI(title="Finance Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "finance"}
