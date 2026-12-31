from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
import httpx

import models  # Ensure all SQLAlchemy models are registered on Base.metadata
from config import settings
from database.base import Base
from database.session import dispose_engine, engine
from router import router
from services.audit_client import audit_client
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.notification_client import notification_client
from services.revenue_client import RevenueClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.delivery_service_url, timeout=settings.lookup_timeout_seconds
    ) as delivery_http, httpx.AsyncClient(
        base_url=settings.revenue_service_url, timeout=settings.lookup_timeout_seconds
    ) as revenue_http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        app.state.delivery_client = DeliveryClient(delivery_http, settings.internal_service_token)
        app.state.revenue_client = RevenueClient(revenue_http, settings.internal_service_token)
        if settings.notifications_enabled:
            notification_client.start(communication_http, settings.internal_service_token)
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "assets")
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "assets")
        yield
        notification_client.stop()
        audit_client.stop()
        await notification_client.drain()
        await audit_client.drain()
        await live_updates.stop()
    await dispose_engine()


app = FastAPI(title="Assets Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ReadRequestsMiddleware)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "assets"}
