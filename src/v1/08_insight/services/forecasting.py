"""Alert rules evaluation and deterministic trend forecasting (no outside AI calls)."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any, Optional
import uuid

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AlertEventNotFoundError,
    AlertRuleNotFoundError,
    InsightServiceError,
    InvalidStateTransitionError,
    MetricNotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from models.analytics import AlertEvent, AlertRule, MetricDaily
import permissions
from schemas.common import PageResponse
from schemas.forecasting import (
    AlertEvaluateRequest,
    AlertEvaluationSummaryResponse,
    AlertEventResponse,
    AlertRuleCreate,
    AlertRuleResponse,
    AlertRuleUpdate,
    ForecastPoint,
    ForecastSummary,
    HistoricalMetricPoint,
    MetricForecastResponse,
    RevenueCashForecastResponse,
    RevenueCashMonthPoint,
)
from services.ceo_metrics import CEO_METRICS, is_ceo_metric
from services.identity_client import Actor
from services.pagination import paginate_by_id
from services.report_clients import ReportClients, ReportSourceFetchError


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _add_months(year: int, month: int, offset: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + offset
    return total // 12, (total % 12) + 1


def _month_str(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _ols_fit(ys: list[float]) -> tuple[float, float, float]:
    """Return (slope, intercept, residual_std) over x = 0..len(ys)-1."""
    n = len(ys)
    if n == 0:
        return 0.0, 0.0, 0.0
    if n == 1:
        return 0.0, ys[0], 0.0
    xs = list(range(n))
    mean_x = (n - 1) / 2.0
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom if denom else 0.0
    intercept = mean_y - slope * mean_x
    residuals = [y - (intercept + slope * x) for x, y in zip(xs, ys)]
    variance = sum(r * r for r in residuals) / max(1, n - 2) if n > 2 else 0.0
    return slope, intercept, math.sqrt(variance)


# --- Alert Rules CRUD --------------------------------------------------------


async def list_alert_rules(
    session: AsyncSession,
    org_id: uuid.UUID,
    metric_code: Optional[str] = None,
    enabled: Optional[bool] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[AlertRuleResponse]:
    query = select(AlertRule).where(AlertRule.organization_id == org_id)
    if metric_code:
        query = query.where(AlertRule.metric_code == metric_code)
    if enabled is not None:
        query = query.where(AlertRule.enabled.is_(enabled))
    rows, page = await paginate_by_id(session, query, AlertRule, limit, cursor)
    return PageResponse(data=[AlertRuleResponse.model_validate(r) for r in rows], page=page)


async def create_alert_rule(
    session: AsyncSession,
    org_id: uuid.UUID,
    payload: AlertRuleCreate,
) -> AlertRuleResponse:
    row = AlertRule(
        organization_id=org_id,
        metric_code=payload.metric_code.strip(),
        condition=payload.condition.model_dump(),
        severity=payload.severity,
        recipients_selector=dict(payload.recipients_selector),
        enabled=payload.enabled,
    )
    session.add(row)
    await session.flush()
    return AlertRuleResponse.model_validate(row)


async def _get_alert_rule(session: AsyncSession, org_id: uuid.UUID, rule_id: uuid.UUID) -> AlertRule:
    row = (
        await session.execute(
            select(AlertRule).where(AlertRule.id == rule_id, AlertRule.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise AlertRuleNotFoundError(str(rule_id))
    return row


async def get_alert_rule(
    session: AsyncSession,
    org_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> AlertRuleResponse:
    return AlertRuleResponse.model_validate(await _get_alert_rule(session, org_id, rule_id))


async def update_alert_rule(
    session: AsyncSession,
    org_id: uuid.UUID,
    rule_id: uuid.UUID,
    payload: AlertRuleUpdate,
) -> AlertRuleResponse:
    row = await _get_alert_rule(session, org_id, rule_id)
    data = payload.model_dump(exclude_unset=True)
    if "metric_code" in data and data["metric_code"] is not None:
        row.metric_code = data["metric_code"].strip()
    if "condition" in data and data["condition"] is not None:
        row.condition = payload.condition.model_dump()
    if "severity" in data and data["severity"] is not None:
        row.severity = data["severity"]
    if "recipients_selector" in data and data["recipients_selector"] is not None:
        row.recipients_selector = dict(data["recipients_selector"])
    if "enabled" in data and data["enabled"] is not None:
        row.enabled = data["enabled"]
    await session.flush()
    return AlertRuleResponse.model_validate(row)


async def delete_alert_rule(
    session: AsyncSession,
    org_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> None:
    row = await _get_alert_rule(session, org_id, rule_id)
    await session.delete(row)
    await session.flush()


# --- Alert Evaluation & Events -----------------------------------------------


def _evaluate_condition(
    operator: str,
    threshold: float,
    latest: float,
    prior_values: list[float],
) -> tuple[bool, float, str]:
    if operator == "gt":
        return latest > threshold, latest, f"Value {latest:.2f} > {threshold:.2f}"
    if operator == "gte":
        return latest >= threshold, latest, f"Value {latest:.2f} >= {threshold:.2f}"
    if operator == "lt":
        return latest < threshold, latest, f"Value {latest:.2f} < {threshold:.2f}"
    if operator == "lte":
        return latest <= threshold, latest, f"Value {latest:.2f} <= {threshold:.2f}"
    if operator == "eq":
        return latest == threshold, latest, f"Value {latest:.2f} == {threshold:.2f}"
    if operator == "pct_drop_gt":
        if not prior_values:
            return False, 0.0, ""
        baseline = sum(prior_values) / len(prior_values)
        if baseline <= 0:
            return False, 0.0, ""
        drop_pct = ((baseline - latest) / baseline) * 100.0
        return (
            drop_pct > threshold,
            round(drop_pct, 4),
            f"Dropped {drop_pct:.1f}% vs prior {len(prior_values)}-day avg ({latest:.2f} vs {baseline:.2f})",
        )
    raise ValidationFailedError([{"field": "condition.operator", "code": "invalid_operator", "message": f"Unsupported operator '{operator}'"}])


def _event_to_response(row: AlertEvent) -> AlertEventResponse:
    return AlertEventResponse(
        id=row.id,
        rule_id=row.rule_id,
        metric_code=row.metric_code,
        evaluated_day=row.evaluated_day,
        observed_value=float(row.observed_value),
        threshold_value=float(row.threshold_value),
        operator=row.operator,
        severity=row.severity,
        status=row.status,
        message=row.message,
        acknowledged_by=row.acknowledged_by,
        acknowledged_at=row.acknowledged_at,
        resolved_at=row.resolved_at,
        created_at=row.created_at,
    )


async def evaluate_alert_rules(
    session: AsyncSession,
    org_id: uuid.UUID,
    payload: AlertEvaluateRequest,
) -> AlertEvaluationSummaryResponse:
    as_of = payload.as_of or _today_utc()
    rules = (
        await session.execute(
            select(AlertRule).where(AlertRule.organization_id == org_id, AlertRule.enabled.is_(True))
        )
    ).scalars().all()

    created_events: list[AlertEventResponse] = []
    for rule in rules:
        cond = rule.condition or {}
        operator = str(cond.get("operator", "gt"))
        threshold = float(cond.get("threshold", 0.0))
        dimension_key = str(cond.get("dimension_key", "global"))
        lookback_days = max(1, int(cond.get("lookback_days", 7)))

        series = (
            await session.execute(
                select(MetricDaily)
                .where(
                    MetricDaily.organization_id == org_id,
                    MetricDaily.metric_code == rule.metric_code,
                    MetricDaily.dimension_key == dimension_key,
                    MetricDaily.day <= as_of,
                )
                .order_by(MetricDaily.day.desc())
                .limit(lookback_days + 1)
            )
        ).scalars().all()
        if not series:
            continue

        latest_row = series[0]
        latest_val = float(latest_row.value)
        prior_vals = [float(r.value) for r in series[1:]]
        triggered, observed, desc = _evaluate_condition(operator, threshold, latest_val, prior_vals)
        if not triggered:
            continue

        existing = (
            await session.execute(
                select(AlertEvent).where(
                    AlertEvent.rule_id == rule.id,
                    AlertEvent.evaluated_day == latest_row.day,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue

        label = cond.get("label") or rule.metric_code
        event = AlertEvent(
            organization_id=org_id,
            rule_id=rule.id,
            metric_code=rule.metric_code,
            evaluated_day=latest_row.day,
            observed_value=observed,
            threshold_value=threshold,
            operator=operator,
            severity=rule.severity,
            status="open",
            message=f"{label}: {desc}",
            created_at=_utc_now(),
        )
        session.add(event)
        await session.flush()
        created_events.append(_event_to_response(event))

    return AlertEvaluationSummaryResponse(
        evaluated_day=as_of,
        rules_checked=len(rules),
        triggered_count=len(created_events),
        events=created_events,
    )


async def list_alert_events(
    session: AsyncSession,
    org_id: uuid.UUID,
    status_filter: Optional[str] = None,
    severity: Optional[str] = None,
    metric_code: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[AlertEventResponse]:
    query = select(AlertEvent).where(AlertEvent.organization_id == org_id)
    if status_filter:
        query = query.where(AlertEvent.status == status_filter)
    if severity:
        query = query.where(AlertEvent.severity == severity)
    if metric_code:
        query = query.where(AlertEvent.metric_code == metric_code)
    rows, page = await paginate_by_id(session, query, AlertEvent, limit, cursor)
    return PageResponse(data=[_event_to_response(r) for r in rows], page=page)


async def _get_alert_event(session: AsyncSession, org_id: uuid.UUID, event_id: uuid.UUID) -> AlertEvent:
    row = (
        await session.execute(
            select(AlertEvent).where(AlertEvent.id == event_id, AlertEvent.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise AlertEventNotFoundError(str(event_id))
    return row


async def acknowledge_alert_event(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_id: uuid.UUID,
    user_id: uuid.UUID,
) -> AlertEventResponse:
    row = await _get_alert_event(session, org_id, event_id)
    if row.status == "resolved":
        raise InvalidStateTransitionError("Cannot acknowledge an already resolved alert event.")
    row.status = "acknowledged"
    row.acknowledged_by = user_id
    row.acknowledged_at = _utc_now()
    await session.flush()
    return _event_to_response(row)


async def resolve_alert_event(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_id: uuid.UUID,
    user_id: uuid.UUID,
) -> AlertEventResponse:
    row = await _get_alert_event(session, org_id, event_id)
    if row.status == "resolved":
        raise InvalidStateTransitionError("Alert event is already resolved.")
    now = _utc_now()
    if row.acknowledged_by is None:
        row.acknowledged_by = user_id
        row.acknowledged_at = now
    row.status = "resolved"
    row.resolved_at = now
    await session.flush()
    return _event_to_response(row)


# --- Deterministic Trend Forecasting -----------------------------------------


def _enforce_metric_access(actor: Actor, metric_code: str) -> None:
    if not is_ceo_metric(metric_code):
        return
    spec = CEO_METRICS.get(metric_code)
    if spec is None:
        raise MetricNotFoundError(metric_code)
    if not actor.has(permissions.CEO_DASHBOARD_READ):
        raise PermissionDeniedError(permissions.CEO_DASHBOARD_READ)
    if spec.financial and not actor.has(permissions.CEO_DASHBOARD_FINANCIALS):
        raise PermissionDeniedError(permissions.CEO_DASHBOARD_FINANCIALS)


async def forecast_metric(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    metric_code: str,
    granularity: str = "day",
    lookback_periods: int = 30,
    horizon_periods: int = 14,
    dimension_key: str = "global",
) -> MetricForecastResponse:
    if granularity not in {"day", "month"}:
        raise ValidationFailedError(
            [{"field": "granularity", "code": "invalid_value", "message": "Use 'day' or 'month'."}]
        )
    _enforce_metric_access(actor, metric_code)

    today = _today_utc()
    if granularity == "day":
        start_day = today - timedelta(days=lookback_periods)
    else:
        sy, sm = _add_months(today.year, today.month, -(lookback_periods - 1))
        start_day = date(sy, sm, 1)

    rows = (
        await session.execute(
            select(MetricDaily)
            .where(
                MetricDaily.organization_id == org_id,
                MetricDaily.metric_code == metric_code,
                MetricDaily.dimension_key == dimension_key,
                MetricDaily.day >= start_day,
                MetricDaily.day <= today,
            )
            .order_by(MetricDaily.day.asc())
        )
    ).scalars().all()

    spec = CEO_METRICS.get(metric_code)
    if granularity == "day":
        historical = [HistoricalMetricPoint(period=r.day.isoformat(), value=round(float(r.value), 4)) for r in rows]
        anchor_day = rows[-1].day if rows else today
    else:
        buckets: dict[str, list[float]] = defaultdict(list)
        for r in rows:
            buckets[_month_str(r.day)].append(float(r.value))
        historical = []
        for month_key in sorted(buckets):
            vals = buckets[month_key]
            agg = vals[-1] if (spec and spec.kind == "stock") else sum(vals)
            historical.append(HistoricalMetricPoint(period=month_key, value=round(agg, 4)))
        if rows:
            anchor_day = date(rows[-1].day.year, rows[-1].day.month, 1)
        else:
            anchor_day = date(today.year, today.month, 1)

    ys = [p.value for p in historical]
    slope, intercept, residual_std = _ols_fit(ys)
    margin = 1.96 * residual_std

    n = len(ys)
    forecast_points: list[ForecastPoint] = []
    for k in range(1, horizon_periods + 1):
        if granularity == "day":
            label = (anchor_day + timedelta(days=k)).isoformat()
        else:
            fy, fm = _add_months(anchor_day.year, anchor_day.month, k)
            label = f"{fy:04d}-{fm:02d}"
        pred = intercept + slope * (n - 1 + k) if n > 0 else 0.0
        forecast_points.append(
            ForecastPoint(
                period=label,
                predicted=round(pred, 2),
                lower=round(pred - margin, 2),
                upper=round(pred + margin, 2),
            )
        )

    avg = (sum(ys) / n) if n else 0.0
    window = ys[-7:] if n >= 7 else ys
    ma = (sum(window) / len(window)) if window else 0.0
    rel_slope = abs(slope) / max(1.0, abs(avg))
    if rel_slope < 0.01 or n < 2:
        trend = "flat"
    elif slope > 0:
        trend = "up"
    else:
        trend = "down"

    return MetricForecastResponse(
        metric_code=metric_code,
        granularity=granularity,  # type: ignore[arg-type]
        lookback_periods=lookback_periods,
        horizon_periods=horizon_periods,
        historical=historical,
        forecast=forecast_points,
        summary=ForecastSummary(
            history_points=n,
            average=round(avg, 2),
            latest=round(ys[-1], 2) if ys else None,
            slope_per_period=round(slope, 4),
            trend=trend,
            moving_average_baseline=round(ma, 2),
        ),
    )


_SALES_REVENUE_DOC_TYPES = frozenset({"tax_invoice", "debit_note", "credit_note"})
_SALES_EXCLUDED_STATUSES = frozenset({"draft", "pending_approval", "cancelled"})


def _accumulate_sales_row(
    row: dict[str, Any],
    sales_taxable: dict[str, float],
    sales_settled: dict[str, float],
) -> None:
    issue_raw = row.get("issue_date")
    if not issue_raw or len(str(issue_raw)) < 7:
        return
    if row.get("doc_type") not in _SALES_REVENUE_DOC_TYPES:
        return
    if row.get("status") in _SALES_EXCLUDED_STATUSES:
        return
    mk = str(issue_raw)[:7]
    sign = -1.0 if row.get("doc_type") == "credit_note" else 1.0
    sales_taxable[mk] += sign * float(row.get("taxable_total") or 0.0)
    sales_settled[mk] += sign * float(row.get("amount_settled") or 0.0)


async def _fetch_sales_monthly_totals(
    report_clients: Optional[ReportClients],
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    start_day: date,
    end_day: date,
) -> tuple[dict[str, float], dict[str, float]]:
    sales_taxable: dict[str, float] = defaultdict(float)
    sales_settled: dict[str, float] = defaultdict(float)
    if report_clients is None:
        return sales_taxable, sales_settled

    after: Optional[str] = None
    seen_cursors: set[str] = set()
    filters = {
        "issue_from": start_day.isoformat(),
        "issue_to": end_day.isoformat(),
    }
    try:
        while True:
            page_rows, next_after = await report_clients.fetch_source_page(
                "sales",
                org_id,
                user_id,
                filters,
                after=after,
                limit=1000,
            )
            for row in page_rows:
                _accumulate_sales_row(row, sales_taxable, sales_settled)
            if not next_after or not page_rows or next_after in seen_cursors:
                break
            seen_cursors.add(next_after)
            after = next_after
    except ReportSourceFetchError as exc:
        if exc.status_code == 403:
            raise InsightServiceError(
                status.HTTP_403_FORBIDDEN,
                "PERMISSION_DENIED",
                "You do not have permission to view sales data.",
            ) from exc
        raise InsightServiceError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "SOURCE_UNAVAILABLE",
            "Sales forecast data could not be loaded right now. Try again.",
        ) from exc

    return sales_taxable, sales_settled


async def forecast_revenue_cash(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    lookback_months: int = 6,
    horizon_months: int = 3,
    report_clients: Optional[ReportClients] = None,
) -> RevenueCashForecastResponse:
    if not (actor.has(permissions.ANALYTICS_READ) or actor.has(permissions.CEO_DASHBOARD_READ)):
        raise PermissionDeniedError(permissions.ANALYTICS_READ)
    include_outflows = actor.has(permissions.CEO_DASHBOARD_FINANCIALS)

    today = _today_utc()
    sy, sm = _add_months(today.year, today.month, -(lookback_months - 1))
    start_day = date(sy, sm, 1)

    month_keys = []
    for offset in range(lookback_months):
        my, mm = _add_months(sy, sm, offset)
        month_keys.append(f"{my:04d}-{mm:02d}")

    sales_taxable, sales_settled = await _fetch_sales_monthly_totals(
        report_clients, org_id, actor.user_id, start_day, today
    )

    metric_codes = ["ceo.revenue"]
    if include_outflows:
        metric_codes.append("ceo.operating_expenses")
    md_rows = (
        await session.execute(
            select(MetricDaily).where(
                MetricDaily.organization_id == org_id,
                MetricDaily.metric_code.in_(metric_codes),
                MetricDaily.dimension_key == "global",
                MetricDaily.day >= start_day,
                MetricDaily.day <= today,
            )
        )
    ).scalars().all()
    snap_rev: dict[str, float] = defaultdict(float)
    snap_exp: dict[str, float] = defaultdict(float)
    has_snap_rev: set[str] = set()
    for r in md_rows:
        mk = _month_str(r.day)
        if r.metric_code == "ceo.revenue":
            snap_rev[mk] += float(r.value)
            has_snap_rev.add(mk)
        elif r.metric_code == "ceo.operating_expenses":
            snap_exp[mk] += float(r.value)

    historical: list[RevenueCashMonthPoint] = []
    rev_series: list[float] = []
    inflow_series: list[float] = []
    outflow_series: list[float] = []

    for mk in month_keys:
        rev_val = snap_rev[mk] if mk in has_snap_rev else sales_taxable[mk]
        inflow_val = sales_settled[mk]
        outflow_val = snap_exp[mk] if include_outflows else None
        net_val = (inflow_val - outflow_val) if outflow_val is not None else None
        rev_series.append(rev_val)
        inflow_series.append(inflow_val)
        if outflow_val is not None:
            outflow_series.append(outflow_val)
        historical.append(
            RevenueCashMonthPoint(
                month=mk,
                revenue=round(rev_val, 2),
                cash_inflow=round(inflow_val, 2),
                cash_outflow=round(outflow_val, 2) if outflow_val is not None else None,
                net_cash=round(net_val, 2) if net_val is not None else None,
                is_forecast=False,
            )
        )

    rev_slope, rev_int, _ = _ols_fit(rev_series)
    inf_slope, inf_int, _ = _ols_fit(inflow_series)
    out_slope, out_int, _ = _ols_fit(outflow_series) if include_outflows else (0.0, 0.0, 0.0)

    n = len(month_keys)
    forecast: list[RevenueCashMonthPoint] = []
    for k in range(1, horizon_months + 1):
        fy, fm = _add_months(today.year, today.month, k)
        mk = f"{fy:04d}-{fm:02d}"
        idx = n - 1 + k
        p_rev = max(0.0, rev_int + rev_slope * idx)
        p_inf = max(0.0, inf_int + inf_slope * idx)
        p_out = max(0.0, out_int + out_slope * idx) if include_outflows else None
        p_net = (p_inf - p_out) if p_out is not None else None
        forecast.append(
            RevenueCashMonthPoint(
                month=mk,
                revenue=round(p_rev, 2),
                cash_inflow=round(p_inf, 2),
                cash_outflow=round(p_out, 2) if p_out is not None else None,
                net_cash=round(p_net, 2) if p_net is not None else None,
                is_forecast=True,
            )
        )

    return RevenueCashForecastResponse(
        lookback_months=lookback_months,
        horizon_months=horizon_months,
        includes_outflows=include_outflows,
        historical=historical,
        forecast=forecast,
        projected_revenue_total=round(sum(p.revenue for p in forecast), 2),
        projected_cash_inflow_total=round(sum(p.cash_inflow for p in forecast), 2),
        projected_net_cash_total=(
            round(sum(p.net_cash for p in forecast if p.net_cash is not None), 2)
            if include_outflows
            else None
        ),
    )
