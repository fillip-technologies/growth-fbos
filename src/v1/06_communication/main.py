from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
import httpx

from config import settings
from router import router
from database.base import Base
from database.session import _session_factory, engine, dispose_engine
import services.channel_worker as channel_worker
from services.audit_client import audit_client
from services.identity_client import IdentityClient
import models  # Ensure all SQLAlchemy models are registered on Base.metadata


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "communication")
        worker = None
        if settings.channel_worker_interval_seconds > 0:
            worker = channel_worker.start_worker(
                _session_factory, app.state.identity_client, settings.channel_worker_interval_seconds
            )
        yield
        if worker is not None:
            worker.cancel()
        await audit_client.drain()
        audit_client.stop()
    await dispose_engine()


app = FastAPI(title="Communication Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "communication"}
