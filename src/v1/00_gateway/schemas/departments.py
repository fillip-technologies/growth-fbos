"""Executive consolidated departments screen (`GET /screens/departments`)."""

from typing import Optional
import uuid

from pydantic import BaseModel

from schemas.ceo import OrganizationRef, Period, Reason


class DepartmentSourceStatus(BaseModel):
    available: bool = False
    reason: Optional[Reason] = None


class DepartmentSources(BaseModel):
    delivery: DepartmentSourceStatus
    management: DepartmentSourceStatus
    people: DepartmentSourceStatus
    budget: DepartmentSourceStatus


class DepartmentRow(BaseModel):
    organization_id: uuid.UUID
    unit_id: uuid.UUID
    name: str
    headcount: Optional[int] = None
    open_tasks: Optional[int] = None
    overdue: Optional[int] = None
    finished: Optional[int] = None
    time_limit_met_pct: Optional[float] = None
    kpi_average_pct: Optional[float] = None
    kpis_red: Optional[int] = None
    budget_spent_pct: Optional[float] = None


class DepartmentsScreen(BaseModel):
    period: Period
    organizations: list[OrganizationRef]
    departments: list[DepartmentRow]
    sources: DepartmentSources
    # A company has more open tasks than Delivery's time-limit scan reads: the time-limit rate is
    # from its oldest open tasks only (open, overdue and finished stay exact).
    time_limits_truncated: bool = False
