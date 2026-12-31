from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
import httpx

from config import settings
from router import router
from database.base import Base
from database.session import _session_factory, engine, dispose_engine
import services.announcement_worker as announcement_worker
import services.channel_worker as channel_worker
from services.audit_client import audit_client
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.people_client import PeopleClient
import models  # Ensure all SQLAlchemy models are registered on Base.metadata


# Tables whose rows belong to one user: only that user's tabs hear of a change, not the whole company.
PERSONAL_TABLES = {
    "announcement_recipients": "user_id",
    "device_tokens": "user_id",
    "inbox_items": "user_id",
    "notification_preferences": "user_id",
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http, httpx.AsyncClient(
        base_url=settings.people_service_url, timeout=settings.people_timeout_seconds
    ) as people_http, httpx.AsyncClient(
        base_url=settings.documents_service_url, timeout=settings.documents_timeout_seconds
    ) as documents_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        app.state.people_client = PeopleClient(people_http, settings.internal_service_token)
        app.state.documents_client = DocumentsClient(documents_http, settings.internal_service_token)
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "communication")
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "communication", personal=PERSONAL_TABLES)
        worker = None
        ann_worker = None
        if settings.channel_worker_interval_seconds > 0:
            worker = channel_worker.start_worker(
                _session_factory, app.state.identity_client, settings.channel_worker_interval_seconds
            )
            ann_worker = announcement_worker.start_worker(
                _session_factory,
                app.state.identity_client,
                app.state.people_client,
                settings.channel_worker_interval_seconds,
            )
        yield
        if worker is not None:
            worker.cancel()
        if ann_worker is not None:
            ann_worker.cancel()
        await audit_client.drain()
        audit_client.stop()
        await live_updates.stop()
    await dispose_engine()


app = FastAPI(title="Communication Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ReadRequestsMiddleware)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "communication"}
