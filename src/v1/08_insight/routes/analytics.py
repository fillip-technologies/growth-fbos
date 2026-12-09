import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

import services.analytics as service
from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, require_any_permission, require_permission
import permissions
from schemas.analytics import (
    DashboardResponse,
    MetricSeriesResponse,
    ReportDefinitionCreate,
    ReportDefinitionResponse,
    ReportDefinitionUpdate,
    ReportRunCreate,
    ReportRunResponse,
    ReportSourceResponse,
)
from schemas.audit import JobResponse
from schemas.common import PageResponse

router = APIRouter(tags=["analytics"])

CAN_READ = Depends(require_permission(permissions.ANALYTICS_READ))
CAN_READ_REPORTS = Depends(
    require_any_permission(permissions.REPORT_READ, permissions.REPORT_MANAGE, permissions.ANALYTICS_READ)
)
CAN_MANAGE_REPORTS = Depends(require_permission(permissions.REPORT_MANAGE))
CAN_RUN_REPORTS = Depends(require_any_permission(permissions.REPORT_READ, permissions.REPORT_RUN))


@router.get("/dashboards/{dashboard_code}", response_model=DashboardResponse, dependencies=[CAN_READ])
async def get_dashboard(
    dashboard_code: str,
    session: DatabaseSession,
    org_id: OrgId,
    period_id: Optional[uuid.UUID] = Query(None),
    vertical_id: Optional[uuid.UUID] = Query(None),
) -> DashboardResponse:
    """Get a dashboard."""
    return await service.get_dashboard(session, org_id, dashboard_code, period_id, vertical_id)


@router.get("/metrics/{metric_code}", response_model=MetricSeriesResponse, dependencies=[CAN_READ])
async def get_metric_series(
    metric_code: str,
    session: DatabaseSession,
    org_id: OrgId,
    from_: date = Query(..., alias="from"),
    to: date = Query(...),
    granularity: Optional[str] = Query(None),
    dimension: Optional[str] = Query(None),
    unit_id: Optional[uuid.UUID] = Query(None),
) -> MetricSeriesResponse:
    """Get a metric time series."""
    return await service.get_metric_series(
        session, org_id, metric_code, from_, to, granularity, dimension, unit_id
    )


@router.get("/report-sources", response_model=list[ReportSourceResponse], dependencies=[CAN_READ_REPORTS])
async def list_report_sources() -> list[ReportSourceResponse]:
    """List ready-made report data sources, columns and allowed filters."""
    return service.list_report_sources()


@router.get("/reports", response_model=PageResponse[ReportDefinitionResponse], dependencies=[CAN_READ_REPORTS])
async def list_reports(
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ReportDefinitionResponse]:
    """List configured analytics report definitions."""
    return await service.list_reports(session, org_id, limit, cursor)


@router.post(
    "/reports",
    response_model=ReportDefinitionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_REPORTS],
)
async def create_report(
    payload: ReportDefinitionCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> ReportDefinitionResponse:
    """Create a custom report definition validated against the source catalog."""
    created = await service.create_report(session, org_id, payload)
    await session.commit()
    return created


@router.patch(
    "/reports/{report_ref}",
    response_model=ReportDefinitionResponse,
    dependencies=[CAN_MANAGE_REPORTS],
)
async def update_report(
    report_ref: str,
    payload: ReportDefinitionUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> ReportDefinitionResponse:
    """Update a custom report definition validated against the source catalog."""
    updated = await service.update_report(session, org_id, report_ref, payload)
    await session.commit()
    return updated


@router.delete(
    "/reports/{report_ref}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_MANAGE_REPORTS],
)
async def delete_report(
    report_ref: str,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    """Delete a custom report definition."""
    await service.delete_report(session, org_id, report_ref)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/reports/{report_code}/runs",
    response_model=JobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[CAN_RUN_REPORTS],
)
async def run_report(
    report_code: str,
    payload: ReportRunCreate,
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> JobResponse:
    """Run a report asynchronously."""
    job = await service.run_report(session, org_id, report_code, payload, caller_user_id, idempotency_key)
    await session.commit()
    return job


@router.get("/report-runs", response_model=PageResponse[ReportRunResponse], dependencies=[CAN_READ_REPORTS])
async def list_report_runs(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    report_code: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ReportRunResponse]:
    """Report runs: the caller's own, or everyone's for those who manage reports."""
    return await service.list_report_runs(
        session, org_id, report_code, status_, limit, cursor, requested_by=_only_own_runs(actor)
    )


@router.get("/report-runs/{run_id}", response_model=ReportRunResponse, dependencies=[CAN_READ_REPORTS])
async def get_report_run(
    run_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> ReportRunResponse:
    """Get a report run (404 for someone else's run unless the caller manages reports)."""
    return await service.get_report_run(session, org_id, run_id, requested_by=_only_own_runs(actor))


def _only_own_runs(actor) -> Optional[uuid.UUID]:
    """
    A run's rows follow the visibility of the person who ran it, so others may not see it:
    only report managers (admins) see every run.
    """
    return None if actor.has(permissions.REPORT_MANAGE) else actor.user_id
