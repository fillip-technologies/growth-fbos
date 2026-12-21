import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx

from config import settings
from database.session import warm_pool
from finance.errors import FinanceError
from router import router
from services.delivery_client import DeliveryClient
from services.documents_client import DocumentsClient
from services.control_client import ControlClient
from services.audit_client import audit_client
from services import customer_sync, finance_client, org_fiscal
from services.finance_client import FinanceClient
from services.identity_client import IdentityClient
from services.mail_client import mail_client
from services.notification_client import notification_client
from services.subject_cleanup_client import SubjectCleanupClient
from services.outbox_tasks import start_task_outbox_loop
from services.amc_renewals import start_loop as start_amc_renewal_loop
from services.recurring_billing import start_loop as start_recurring_billing
from services.service_renewal_reminders import start_reminder_loop
from services.website_lead_import import start_import_loop
from services.website_leads_client import website_leads_client
from utils.timing import ServerTimingMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.documents_service_url, timeout=settings.documents_timeout_seconds
    ) as documents_http, httpx.AsyncClient(
        base_url=settings.delivery_service_url, timeout=settings.delivery_timeout_seconds
    ) as delivery_http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http, httpx.AsyncClient(
        base_url=settings.control_service_url, timeout=settings.control_timeout_seconds
    ) as control_http, httpx.AsyncClient(
        base_url=settings.finance_service_url, timeout=settings.finance_timeout_seconds
    ) as finance_http, httpx.AsyncClient(
        timeout=settings.cleanup_timeout_seconds
    ) as cleanup_http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http, httpx.AsyncClient(
        headers={"Authorization": f"Bearer {settings.website_leads_api_key}"},
        timeout=settings.website_leads_timeout_seconds,
    ) as website_http:
        app.state.identity_client = IdentityClient(http, settings.internal_service_token)
        org_fiscal.start(app.state.identity_client)
        finance_client.start(FinanceClient(finance_http, settings.internal_service_token))
        app.state.documents_client = DocumentsClient(documents_http, settings.internal_service_token)
        app.state.delivery_client = DeliveryClient(delivery_http, settings.internal_service_token)
        app.state.control_client = ControlClient(control_http, settings.internal_service_token)
        app.state.subject_cleanup_client = SubjectCleanupClient(
            cleanup_http,
            {
                "control": f"{settings.control_service_url.rstrip('/')}/api/control/v1" if settings.control_service_url else "",
                "documents": f"{settings.documents_service_url.rstrip('/')}/api/documents/v1" if settings.documents_service_url else "",
                "communication": settings.communication_service_url.rstrip("/") if settings.communication_service_url else "",
                "management": f"{settings.management_service_url.rstrip('/')}/api/management/v1" if settings.management_service_url else "",
                "assets": f"{settings.assets_service_url.rstrip('/')}/api/assets/v1" if settings.assets_service_url else "",
                "delivery": f"{settings.delivery_service_url.rstrip('/')}/api/delivery/v1" if settings.delivery_service_url else "",
            },
            settings.internal_service_token,
        )
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "revenue")
        if settings.communication_service_url:
            notification_client.start(communication_http, settings.internal_service_token)
            mail_client.start(communication_http, settings.internal_service_token)
        if settings.website_leads_api_key:
            website_leads_client.start(
                website_http, settings.website_leads_url, settings.website_leads_organization_id
            )
        await warm_pool()
        import_task = None
        if settings.website_leads_import_enabled:
            import_task = start_import_loop(
                website_leads_client,
                settings.website_leads_organization_id,
                settings.website_leads_import_interval_seconds,
            )
        reminder_task = None
        if settings.service_renewal_reminders_enabled:
            reminder_task = start_reminder_loop(
                notification_client,
                settings.service_renewal_reminder_days,
                settings.service_renewal_reminder_interval_seconds,
            )
        recurring_billing_task = None
        if settings.recurring_billing_interval_seconds > 0:
            recurring_billing_task = start_recurring_billing(settings.recurring_billing_interval_seconds, app.state.delivery_client)
        task_outbox_task = None
        if settings.task_outbox_worker_enabled and settings.delivery_service_url:
            task_outbox_task = start_task_outbox_loop(
                delivery_http,
                settings.internal_service_token,
                settings.task_outbox_interval_seconds,
                finance_http if settings.finance_service_url else None,
            )
        amc_renewal_task = None
        if settings.amc_renewal_interval_seconds > 0:
            amc_renewal_task = start_amc_renewal_loop(settings.amc_renewal_interval_seconds)
        yield
        for task in (import_task, reminder_task, task_outbox_task, recurring_billing_task, amc_renewal_task):
            if task is None:
                continue
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        org_fiscal.stop()
        finance_client.stop()
        website_leads_client.stop()
        await website_leads_client.drain()
        notification_client.stop()
        mail_client.stop()
        audit_client.stop()
        await notification_client.drain()
        await audit_client.drain()


customer_sync.register()
app = FastAPI(title="Revenue Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ServerTimingMiddleware)


@app.exception_handler(FinanceError)
async def finance_error_handler(request: Request, error: FinanceError) -> JSONResponse:
    """Tax and billing errors in the same body as every other revenue error."""
    return JSONResponse(status_code=error.status_code, content={"detail": error.body()})


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "revenue"}
