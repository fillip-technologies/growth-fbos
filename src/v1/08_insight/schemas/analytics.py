import uuid
from datetime import date, datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class WidgetResponse(BaseModel):
    id: str
    type: str
    title: str
    metric_code: Optional[str] = None
    data: Optional[dict[str, Any]] = None


class DashboardResponse(BaseModel):
    code: str
    title: str
    refreshed_at: datetime
    widgets: list[WidgetResponse]


class MetricPoint(BaseModel):
    period: str
    value: float
    dimension_value: Optional[str] = None


class MetricSeriesResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    metric_code: str
    from_: date = Field(alias="from")
    to: date
    granularity: str
    dimension: Optional[str] = None
    points: list[MetricPoint]


class ReportSourceColumnResponse(BaseModel):
    key: str
    label: str
    type: str


class ReportSourceFilterResponse(BaseModel):
    key: str
    label: str
    type: str
    options: Optional[list[str]] = None


class ReportSourceResponse(BaseModel):
    key: str
    label: str
    columns: list[ReportSourceColumnResponse]
    filters: list[ReportSourceFilterResponse]


class ReportDefinitionCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    source: str = Field(..., min_length=1, max_length=100)
    columns: list[str]
    filters: dict[str, Any] = Field(default_factory=dict)
    code: Optional[str] = Field(None, min_length=1, max_length=100)
    schedule_rule: Optional[str] = Field(None, max_length=100)


class ReportDefinitionUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    source: Optional[str] = Field(None, min_length=1, max_length=100)
    columns: Optional[list[str]] = None
    filters: Optional[dict[str, Any]] = None
    schedule_rule: Optional[str] = Field(None, max_length=100)


class ReportRunCreate(BaseModel):
    parameters: dict[str, Any] = Field(default_factory=dict)
    format: str = "csv"


class ReportRunOutput(BaseModel):
    document_id: Optional[uuid.UUID] = None
    file_name: Optional[str] = None


class ReportRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    report_code: str
    report_name: Optional[str] = None
    format: str = "csv"
    status: str
    requested_by: Optional[dict[str, Any]] = None
    parameters: Optional[dict[str, Any]] = None
    output: Optional[ReportRunOutput] = None
    row_count: Optional[int] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: Optional[str] = None


class ReportDefinitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    dataset: str
    source: str
    columns: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    parameters_schema: Optional[dict[str, Any]] = None
    schedule_rule: Optional[str] = None
