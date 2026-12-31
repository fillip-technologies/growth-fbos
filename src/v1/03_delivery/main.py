import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import httpx

from config import settings
from database.session import async_session_factory, dispose_engine, warm_pool
from router import router
from services.calendars import working_calendars
from services import documents_client
from services.audit_client import audit_client
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient
from services.live_updates import ReadRequestsMiddleware, live_updates
from services.people_cost_client import PeopleCostClient
from services.people_hr_client import PeopleHrClient
from services.revenue_client import RevenueClient
from services.subject_cleanup_client import SubjectCleanupClient
from services.outbox_worker import start_worker
from utils.timing import ServerTimingMiddleware


# The service's own messages (the worker starting, notifications given up) reach the container
# log from INFO up. Libraries keep Python's default (warnings), so httpx doesn't log every call.
_log_handler = logging.StreamHandler()
_log_handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
_delivery_log = logging.getLogger("delivery")
_delivery_log.setLevel(logging.INFO)
_delivery_log.addHandler(_log_handler)
_delivery_log.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with httpx.AsyncClient(
        base_url=settings.identity_service_url, timeout=settings.identity_timeout_seconds
    ) as http, httpx.AsyncClient(
        base_url=settings.communication_service_url, timeout=settings.notification_timeout_seconds
    ) as communication_http, httpx.AsyncClient(
        base_url=settings.revenue_service_url, timeout=settings.notification_timeout_seconds
    ) as revenue_http, httpx.AsyncClient(
        base_url=settings.people_service_url, timeout=settings.identity_timeout_seconds
    ) as people_http, httpx.AsyncClient(
        base_url=settings.documents_service_url, timeout=settings.documents_timeout_seconds
    ) as documents_http, httpx.AsyncClient(
        timeout=settings.cleanup_timeout_seconds
    ) as cleanup_http, httpx.AsyncClient(
        base_url=settings.insight_service_url, timeout=settings.audit_timeout_seconds
    ) as insight_http:
        identity = IdentityClient(http, settings.internal_service_token)
        app.state.identity_client = identity
        app.state.revenue_client = RevenueClient(
            revenue_http if settings.revenue_service_url else None, settings.internal_service_token
        )
        app.state.people_hr_client = PeopleHrClient(
            people_http if settings.people_service_url else None, settings.internal_service_token
        )
        app.state.people_cost_client = PeopleCostClient(
            people_http if settings.people_service_url else None, settings.internal_service_token
        )
        app.state.subject_cleanup_client = SubjectCleanupClient(
            cleanup_http,
            {
                "control": f"{settings.control_service_url.rstrip('/')}/api/control/v1" if settings.control_service_url else "",
                "documents": f"{settings.documents_service_url.rstrip('/')}/api/documents/v1" if settings.documents_service_url else "",
                "communication": settings.communication_service_url.rstrip("/") if settings.communication_service_url else "",
                "management": f"{settings.management_service_url.rstrip('/')}/api/management/v1" if settings.management_service_url else "",
                "assets": f"{settings.assets_service_url.rstrip('/')}/api/assets/v1" if settings.assets_service_url else "",
                "finance": f"{settings.finance_service_url.rstrip('/')}/api/finance/v1" if settings.finance_service_url else "",
                "revenue": f"{settings.revenue_service_url.rstrip('/')}/api/revenue/v1" if settings.revenue_service_url else "",
            },
            settings.internal_service_token,
        )
        documents_client.configure(DocumentsClient(documents_http, settings.internal_service_token))
        if settings.audit_enabled:
            audit_client.start(insight_http, settings.internal_service_token, "delivery")
        live_updates.start(settings.gateway_service_url, settings.internal_service_token, "delivery")
        working_calendars.start(identity)
        await warm_pool()
        worker = None
        if settings.worker_enabled:
            worker = start_worker(
                async_session_factory, communication_http, settings.internal_service_token, identity, identity,
                settings.worker_interval_seconds, revenue_http if settings.revenue_service_url else None,
                revenue_lookup=app.state.revenue_client, people_hr=app.state.people_hr_client,
            )
        yield
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        working_calendars.stop()
        audit_client.stop()
        await audit_client.drain()
        await live_updates.stop()
        documents_client.configure(None)
    await dispose_engine()


app = FastAPI(title="Delivery Service", version="1.0.0", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    The usual 422, except for a file's rows being checked: those carry pay (agreed prices, team cost amounts), and the
    usual answer repeats the value that was wrong. There the error says where and why, never what.
    """
    if request.method == "POST" and "/project-imports/" in request.url.path and request.url.path.endswith("/rows"):
        errors = [{k: v for k, v in error.items() if k not in ("input", "ctx", "url")} for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})
    return await request_validation_exception_handler(request, exc)


app.include_router(router)
app.add_middleware(ServerTimingMiddleware)
app.add_middleware(ReadRequestsMiddleware)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    return {"status": "ok", "service": "delivery"}
