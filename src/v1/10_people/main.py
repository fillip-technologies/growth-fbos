import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

import httpx

import models  # Ensure all SQLAlchemy models are registered on Base.metadata
from config import settings
from database.base import Base
from database.session import dispose_engine, engine
from router import router
from services.control_client import ControlClient
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.management_client import ManagementClient
from services.revenue_client import RevenueClient
from services.audit_client import audit_client
from services.notification_client import notification_client
from services.outbox_tasks import log_if_stopped as log_task_outbox_stop
from services.outbox_tasks import run_forever as run_task_outbox_forever
from services.role_change_worker import run_forever

logger = logging.getLogger("people.service")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http, httpx.AsyncClient(
        base_url=settings.control_service_url, timeout=settings.control_timeout_seconds
    ) as control_http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http, httpx.AsyncClient(
        base_url=settings.delivery_service_url, timeout=settings.delivery_timeout_seconds
    ) as delivery_http, httpx.AsyncClient(
        base_url=settings.documents_service_url, timeout=settings.documents_timeout_seconds
    ) as documents_http, httpx.AsyncClient(
        base_url=settings.management_service_url, timeout=settings.management_timeout_seconds
    ) as management_http, httpx.AsyncClient(
        base_url=settings.finance_service_url, timeout=settings.finance_timeout_seconds
    ) as finance_http, httpx.AsyncClient(
        base_url=settings.revenue_service_url, timeout=settings.revenue_timeout_seconds
    ) as revenue_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        app.state.control_client = ControlClient(control_http, settings.internal_service_token)
        app.state.documents_client = DocumentsClient(documents_http, settings.internal_service_token)
        app.state.revenue_client = RevenueClient(revenue_http, settings.internal_service_token)
        app.state.management_client = ManagementClient(management_http, settings.internal_service_token)
        if settings.notifications_enabled:
            notification_client.start(communication_http, settings.internal_service_token)
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "people")
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "people")
        worker_task = asyncio.create_task(run_forever(app.state.identity_client, app.state.control_client)) if settings.role_change_worker_enabled else None
        task_outbox_task = (
            asyncio.create_task(
                run_task_outbox_forever(
                    delivery_http,
                    settings.internal_service_token,
                    settings.task_outbox_interval_seconds,
                    finance_http=finance_http if settings.finance_service_url else None,
                )
            )
            if settings.task_outbox_worker_enabled and settings.delivery_service_url
            else None
        )
        if task_outbox_task is not None:
            task_outbox_task.add_done_callback(log_task_outbox_stop)
        yield
        if worker_task is not None:
            worker_task.cancel()
        if task_outbox_task is not None:
            task_outbox_task.cancel()
        notification_client.stop()
        audit_client.stop()
        await notification_client.drain()
        await audit_client.drain()
        await live_updates.stop()
    await dispose_engine()


app = FastAPI(title="People Service (HCM & ATS)", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ReadRequestsMiddleware)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {
            "field": str(err.get("loc", [""])[-1]) if err.get("loc") else None,
            "issue": err.get("msg", "Invalid value"),
        }
        for err in exc.errors()
    ]
    detail_msg = "; ".join(f"{e['field']}: {e['issue']}" if e['field'] else e['issue'] for e in errors)
    return JSONResponse(
        status_code=422,
        content={
            "type": "https://docs.fbos.example.com/errors/VALIDATION_ERROR",
            "title": "Validation Error",
            "status": 422,
            "code": "VALIDATION_ERROR",
            "detail": detail_msg or "One or more fields failed validation.",
            "instance": str(request.url.path),
            "errors": errors,
            "retryable": False,
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    code = "HTTP_ERROR"
    detail = str(exc.detail)
    errors = None

    if isinstance(exc.detail, dict):
        code = exc.detail.get("code", "HTTP_ERROR")
        detail = exc.detail.get("message", exc.detail.get("detail", str(exc.detail)))
        errors = exc.detail.get("details")

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "type": f"https://docs.fbos.example.com/errors/{code}",
            "title": code.replace("_", " ").title(),
            "status": exc.status_code,
            "code": code,
            "detail": detail,
            "instance": str(request.url.path),
            "errors": errors,
            "retryable": exc.status_code in (429, 503, 504),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled server exception at %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "type": "https://docs.fbos.example.com/errors/INTERNAL_SERVER_ERROR",
            "title": "Internal Server Error",
            "status": 500,
            "code": "INTERNAL_SERVER_ERROR",
            "detail": "An internal server error occurred while processing the request.",
            "instance": str(request.url.path),
            "retryable": True,
        },
    )


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "people"}
