import uuid
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, ReportClientsDep, UserId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.forecasting import (
    AlertEvaluateRequest,
    AlertEvaluationSummaryResponse,
    AlertEventResponse,
    AlertRuleCreate,
    AlertRuleResponse,
    AlertRuleUpdate,
    MetricForecastResponse,
    RevenueCashForecastResponse,
)
import services.forecasting as service

router = APIRouter(tags=["alerts-and-forecast"])

CAN_READ_ANALYTICS = Depends(require_permission(permissions.ANALYTICS_READ))
CAN_MANAGE_ALERTS = Depends(require_permission(permissions.ALERT_MANAGE))


# --- Alert Rules & Events ----------------------------------------------------


@router.get("/alert-rules", response_model=PageResponse[AlertRuleResponse], dependencies=[CAN_READ_ANALYTICS])
async def list_alert_rules(
    session: DatabaseSession,
    org_id: OrgId,
    metric_code: Optional[str] = Query(None),
    enabled: Optional[bool] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AlertRuleResponse]:
    return await service.list_alert_rules(
        session, org_id, metric_code=metric_code, enabled=enabled, limit=limit, cursor=cursor
    )


@router.post(
    "/alert-rules",
    response_model=AlertRuleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_ALERTS],
)
async def create_alert_rule(
    payload: AlertRuleCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> AlertRuleResponse:
    row = await service.create_alert_rule(session, org_id, payload)
    await session.commit()
    return row


@router.get("/alert-rules/{rule_id}", response_model=AlertRuleResponse, dependencies=[CAN_READ_ANALYTICS])
async def get_alert_rule(
    rule_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> AlertRuleResponse:
    return await service.get_alert_rule(session, org_id, rule_id)


@router.patch("/alert-rules/{rule_id}", response_model=AlertRuleResponse, dependencies=[CAN_MANAGE_ALERTS])
async def update_alert_rule(
    rule_id: uuid.UUID,
    payload: AlertRuleUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> AlertRuleResponse:
    row = await service.update_alert_rule(session, org_id, rule_id, payload)
    await session.commit()
    return row


@router.delete(
    "/alert-rules/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_MANAGE_ALERTS],
)
async def delete_alert_rule(
    rule_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    await service.delete_alert_rule(session, org_id, rule_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/alert-rules/evaluate",
    response_model=AlertEvaluationSummaryResponse,
    dependencies=[CAN_MANAGE_ALERTS],
)
async def evaluate_alert_rules(
    session: DatabaseSession,
    org_id: OrgId,
    payload: Optional[AlertEvaluateRequest] = None,
) -> AlertEvaluationSummaryResponse:
    res = await service.evaluate_alert_rules(session, org_id, payload or AlertEvaluateRequest())
    await session.commit()
    return res


@router.get("/alert-events", response_model=PageResponse[AlertEventResponse], dependencies=[CAN_READ_ANALYTICS])
async def list_alert_events(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    severity: Optional[str] = Query(None),
    metric_code: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AlertEventResponse]:
    return await service.list_alert_events(
        session, org_id, status_filter=status_, severity=severity, metric_code=metric_code, limit=limit, cursor=cursor
    )


@router.post(
    "/alert-events/{event_id}/acknowledge",
    response_model=AlertEventResponse,
    dependencies=[CAN_MANAGE_ALERTS],
)
async def acknowledge_alert_event(
    event_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> AlertEventResponse:
    row = await service.acknowledge_alert_event(session, org_id, event_id, user_id)
    await session.commit()
    return row


@router.post(
    "/alert-events/{event_id}/resolve",
    response_model=AlertEventResponse,
    dependencies=[CAN_MANAGE_ALERTS],
)
async def resolve_alert_event(
    event_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> AlertEventResponse:
    row = await service.resolve_alert_event(session, org_id, event_id, user_id)
    await session.commit()
    return row


# --- Deterministic Forecasting (no outside AI calls) -------------------------


@router.get(
    "/forecasts/revenue-cash",
    response_model=RevenueCashForecastResponse,
    dependencies=[CAN_READ_ANALYTICS],
)
async def forecast_revenue_cash(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    report_clients: ReportClientsDep,
    lookback_months: int = Query(6, ge=2, le=24),
    horizon_months: int = Query(3, ge=1, le=12),
) -> RevenueCashForecastResponse:
    return await service.forecast_revenue_cash(
        session,
        org_id,
        actor,
        lookback_months=lookback_months,
        horizon_months=horizon_months,
        report_clients=report_clients,
    )


@router.get(
    "/forecasts/{metric_code}",
    response_model=MetricForecastResponse,
    dependencies=[CAN_READ_ANALYTICS],
)
async def forecast_metric(
    metric_code: str,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    granularity: Literal["day", "month"] = Query("day"),
    lookback_periods: int = Query(30, ge=3, le=180),
    horizon_periods: int = Query(14, ge=1, le=90),
    dimension_key: str = Query("global"),
) -> MetricForecastResponse:
    return await service.forecast_metric(
        session,
        org_id,
        actor,
        metric_code,
        granularity=granularity,
        lookback_periods=lookback_periods,
        horizon_periods=horizon_periods,
        dimension_key=dimension_key,
    )
