import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import httpx

from config import settings
from database.session import async_session_factory, warm_pool
from finance.errors import FinanceError
from router import router
from services import lead_enrichment, prospect_domains, prospect_runs
from services.provider_clients import ProviderHttp, connectors_for as connectors_of_company
from services.website_reader import WebsiteReader
from services.delivery_client import DeliveryClient
from services.documents_client import DocumentsClient
from services.control_client import ControlClient
from services.audit_client import audit_client
from services import customer_sync, finance_client, org_fiscal
from services.finance_client import FinanceClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.mail_client import mail_client
from services.notification_client import notification_client
from services.subject_cleanup_client import SubjectCleanupClient
from services.outbox_tasks import start_task_outbox_loop
from services.amc_renewals import start_loop as start_amc_renewal_loop
from services.recurring_billing import start_loop as start_recurring_billing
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
    ) as website_http, httpx.AsyncClient(
        base_url=settings.apollo_base_url, timeout=settings.apollo_timeout_seconds
    ) as apollo_http, httpx.AsyncClient(
        base_url=settings.opencorporates_base_url, timeout=settings.opencorporates_timeout_seconds
    ) as opencorporates_http, httpx.AsyncClient(
        base_url=settings.companies_house_base_url, timeout=settings.companies_house_timeout_seconds
    ) as companies_house_http, httpx.AsyncClient(
        base_url=settings.colorado_base_url, timeout=settings.colorado_timeout_seconds
    ) as colorado_http, httpx.AsyncClient(
        base_url=settings.newreg_base_url, timeout=settings.newreg_timeout_seconds
    ) as newreg_http:
        # The clients hold no key: each request or run puts the company's own key on (services/provider_clients.py).
        provider_http = ProviderHttp(
            apollo=apollo_http, opencorporates=opencorporates_http, companies_house=companies_house_http,
            colorado=colorado_http, newreg=newreg_http,
        )
        app.state.provider_http = provider_http
        app.state.website_reader = WebsiteReader(
            user_agent=settings.prospect_reader_user_agent, total_seconds=settings.prospect_reader_total_seconds,
            max_bytes=settings.prospect_reader_max_bytes,
        )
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
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "revenue")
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
        prospect_run_task = None
        if settings.prospect_runs_enabled:
            # Every company with a source switched on, each with its own keys read at the time of its run.
            async def connectors_for(org_id):
                return await connectors_of_company(async_session_factory, provider_http, org_id)

            async def after_pass() -> None:
                try:
                    await prospect_domains.checks_and_cleanup_all(
                        async_session_factory, app.state.website_reader
                    )
                except Exception as exc:  # noqa: BLE001 - pending mobile polling below still runs
                    logging.getLogger("revenue.prospect_runs").warning(
                        "Domain checks and cleanup failed: %s", type(exc).__name__
                    )
                await lead_enrichment.poll_pending_mobiles(async_session_factory, provider_http)

            prospect_run_task = asyncio.get_running_loop().create_task(
                prospect_runs.run_loop(
                    async_session_factory, connectors_for, settings.prospect_run_interval_seconds,
                    after_pass=after_pass,
                )
            )
            prospect_run_task.add_done_callback(prospect_runs.report_stopped_loop)
        prospect_domain_task = None
        if settings.prospect_domain_polling_enabled:
            prospect_domain_task = asyncio.get_running_loop().create_task(
                prospect_domains.poll_loop(
                    async_session_factory, prospect_domains.NewregConnector(newreg_http),
                    settings.domain_poll_interval_seconds,
                )
            )
            prospect_domain_task.add_done_callback(prospect_runs.report_stopped_loop)
        yield
        for task in (
            import_task, task_outbox_task, recurring_billing_task, amc_renewal_task, prospect_run_task,
            prospect_domain_task,
        ):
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
        await live_updates.stop()


customer_sync.register()
app = FastAPI(title="Revenue Service", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(ServerTimingMiddleware)
app.add_middleware(ReadRequestsMiddleware)


@app.exception_handler(FinanceError)
async def finance_error_handler(request: Request, error: FinanceError) -> JSONResponse:
    """Tax and billing errors in the same body as every other revenue error."""
    return JSONResponse(status_code=error.status_code, content={"detail": error.body()})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, error: RequestValidationError) -> JSONResponse:
    """
    FastAPI's usual 422 body, except that the provider-key routes never repeat what was sent: a key that fails
    validation (say, a number instead of text) must not come back in the answer, where a log or a proxy could keep it.
    """
    errors = error.errors()
    if "/prospects/keys" in request.url.path:
        errors = [{key: value for key, value in item.items() if key not in ("input", "ctx")} for item in errors]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "revenue"}
