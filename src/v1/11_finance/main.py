import asyncio
from contextlib import asynccontextmanager, suppress
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx

import models  # noqa: F401 — registers every ORM class on Base.metadata
from config import settings
from database.session import dispose_engine
from finance.errors import FinanceError
from router import router
from services.control_client import ControlClient
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services import mail_client, org_fiscal, revenue_client
from services.mail_client import MailClient
from services.notification_client import notification_client
from services.outbox_worker import start_outbox_loop
from services.razorpay_client import RazorpayClient
from services.recurring_runner import start_recurring_loop
from services.reminder_runner import start_reminder_loop
from services.revenue_client import RevenueClient
from services.webhook_worker import start_webhook_loop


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
        base_url=settings.revenue_service_url, timeout=settings.revenue_timeout_seconds
    ) as revenue_http, httpx.AsyncClient(
        base_url=settings.assets_service_url, timeout=settings.assets_timeout_seconds
    ) as assets_http, httpx.AsyncClient(
        base_url=settings.razorpay_api_base_url, timeout=settings.razorpay_timeout_seconds
    ) as razorpay_http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as notification_http:
        if settings.notifications_enabled:
            notification_client.start(notification_http, settings.internal_service_token)
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        app.state.control_client = ControlClient(control_http, settings.internal_service_token)
        app.state.delivery_client = DeliveryClient(delivery_http, settings.internal_service_token)
        app.state.razorpay_client = RazorpayClient(razorpay_http)
        org_fiscal.start(app.state.identity_client)
        revenue_client.start(RevenueClient(revenue_http, settings.internal_service_token))
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "finance")
        # Invoice and statement emails (step 7.7); with no communication URL, sending answers 503.
        mail_http = (
            httpx.AsyncClient(base_url=settings.communication_service_url, timeout=settings.communication_timeout_seconds)
            if settings.communication_service_url
            else None
        )
        mail_client.start(MailClient(mail_http, settings.internal_service_token) if mail_http else None)
        outbox_task = None
        if settings.outbox_worker_enabled:
            outbox_task = start_outbox_loop(
                {
                    "assets": assets_http if settings.assets_service_url else None,
                    "revenue": revenue_http if settings.revenue_service_url else None,
                    "delivery": delivery_http if settings.delivery_service_url else None,
                },
                settings.internal_service_token,
                settings.outbox_interval_seconds,
                razorpay_client=app.state.razorpay_client,
            )
        recurring_task = None
        recurring_task = (
            start_recurring_loop(settings.recurring_interval_seconds)
            if settings.recurring_interval_seconds
            else None
        )
        webhook_task = (
            start_webhook_loop(settings.webhook_interval_seconds)
            if settings.webhook_interval_seconds
            else None
        )
        reminder_task = (
            start_reminder_loop(settings.reminder_interval_seconds, app.state.razorpay_client)
            if settings.reminder_interval_seconds
            else None
        )
        yield
        notification_client.stop()
        await notification_client.drain()
        if reminder_task is not None:
            reminder_task.cancel()
            with suppress(asyncio.CancelledError):
                await reminder_task
        if webhook_task is not None:
            webhook_task.cancel()
            with suppress(asyncio.CancelledError):
                await webhook_task
        if recurring_task is not None:
            recurring_task.cancel()
            with suppress(asyncio.CancelledError):
                await recurring_task
        if outbox_task is not None:
            outbox_task.cancel()
            with suppress(asyncio.CancelledError):
                await outbox_task
        mail_client.stop()
        if mail_http is not None:
            await mail_http.aclose()
        revenue_client.stop()
        org_fiscal.stop()
        await live_updates.stop()
    await dispose_engine()


app = FastAPI(title="Finance Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ReadRequestsMiddleware)


@app.exception_handler(FinanceError)
async def finance_error_handler(request: Request, error: FinanceError) -> JSONResponse:
    """Tax and billing errors in the same body as every other error."""
    return JSONResponse(status_code=error.status_code, content={"detail": error.body()})


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "finance"}
