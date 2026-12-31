import asyncio
from contextlib import asynccontextmanager, suppress
from typing import AsyncIterator

from fastapi import FastAPI
import httpx

from config import settings
from database.base import Base
from database.session import _session_factory, dispose_engine, engine
import models  # noqa: F401 — registers all SQLAlchemy models on Base.metadata
from router import router
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.report_clients import ReportClients
from services.report_worker import run_forever


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.documents_service_url, timeout=settings.service_timeout_seconds
    ) as documents_http, httpx.AsyncClient(
        base_url=settings.delivery_service_url, timeout=settings.service_timeout_seconds
    ) as delivery_http, httpx.AsyncClient(
        base_url=settings.people_service_url, timeout=settings.service_timeout_seconds
    ) as people_http, httpx.AsyncClient(
        base_url=settings.finance_service_url, timeout=settings.service_timeout_seconds
    ) as finance_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        clients = ReportClients(
            documents_http=documents_http,
            source_clients={
                "sales": finance_http,
                "tasks": delivery_http,
                "leave": people_http,
                "expenses": finance_http,
            },
            internal_token=settings.internal_service_token,
        )
        app.state.report_clients = clients
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "insight")
        worker_task = (
            asyncio.create_task(
                run_forever(
                    _session_factory,
                    clients,
                    poll_interval_seconds=settings.report_worker_interval_seconds,
                    row_cap=settings.report_row_cap,
                )
            )
            if settings.report_worker_enabled
            else None
        )
        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                with suppress(asyncio.CancelledError):
                    await worker_task
            await live_updates.stop()
    await dispose_engine()


app = FastAPI(title="Insight Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ReadRequestsMiddleware)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "insight"}
