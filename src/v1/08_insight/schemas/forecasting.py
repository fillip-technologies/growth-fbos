from datetime import date, datetime
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


AlertOperator = Literal["gt", "gte", "lt", "lte", "eq", "pct_drop_gt"]
AlertSeverity = Literal["info", "warning", "critical"]
AlertEventStatus = Literal["open", "acknowledged", "resolved"]


class AlertCondition(BaseModel):
    operator: AlertOperator
    threshold: float
    dimension_key: str = Field("global", max_length=100)
    lookback_days: int = Field(7, ge=1, le=90)
    label: Optional[str] = Field(None, max_length=200)


class AlertRuleCreate(BaseModel):
    metric_code: str = Field(..., min_length=1, max_length=100)
    condition: AlertCondition
    severity: AlertSeverity = "warning"
    recipients_selector: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class AlertRuleUpdate(BaseModel):
    metric_code: Optional[str] = Field(None, min_length=1, max_length=100)
    condition: Optional[AlertCondition] = None
    severity: Optional[AlertSeverity] = None
    recipients_selector: Optional[dict[str, Any]] = None
    enabled: Optional[bool] = None


class AlertRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    metric_code: str
    condition: dict[str, Any]
    severity: str
    recipients_selector: dict[str, Any]
    enabled: bool


class AlertEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    rule_id: uuid.UUID
    metric_code: str
    evaluated_day: date
    observed_value: float
    threshold_value: float
    operator: str
    severity: str
    status: str
    message: str
    acknowledged_by: Optional[uuid.UUID] = None
    acknowledged_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime


class AlertEvaluateRequest(BaseModel):
    as_of: Optional[date] = None


class AlertEvaluationSummaryResponse(BaseModel):
    evaluated_day: date
    rules_checked: int
    triggered_count: int
    events: list[AlertEventResponse]


class HistoricalMetricPoint(BaseModel):
    period: str
    value: float


class ForecastPoint(BaseModel):
    period: str
    predicted: float
    lower: float
    upper: float


class ForecastSummary(BaseModel):
    history_points: int
    average: float
    latest: Optional[float] = None
    slope_per_period: float
    trend: Literal["up", "down", "flat"]
    moving_average_baseline: float


class MetricForecastResponse(BaseModel):
    metric_code: str
    method: Literal["linear_trend_ols"] = "linear_trend_ols"
    granularity: Literal["day", "month"]
    lookback_periods: int
    horizon_periods: int
    historical: list[HistoricalMetricPoint]
    forecast: list[ForecastPoint]
    summary: ForecastSummary


class RevenueCashMonthPoint(BaseModel):
    month: str
    revenue: float
    cash_inflow: float
    cash_outflow: Optional[float] = None
    net_cash: Optional[float] = None
    is_forecast: bool


class RevenueCashForecastResponse(BaseModel):
    method: Literal["linear_trend_ols"] = "linear_trend_ols"
    lookback_months: int
    horizon_months: int
    includes_outflows: bool
    historical: list[RevenueCashMonthPoint]
    forecast: list[RevenueCashMonthPoint]
    projected_revenue_total: float
    projected_cash_inflow_total: float
    projected_net_cash_total: Optional[float] = None
