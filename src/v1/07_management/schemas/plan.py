"""Combined plan read schema (`GET /plan`): cascading goals -> KPIs -> initiatives -> milestones."""
from __future__ import annotations

from typing import Optional
import uuid

from pydantic import BaseModel

from schemas.common import UserRef
from schemas.kpi import ScorecardKpi
from schemas.planning import CheckInResponse, GoalScope, InitiativeResponse, MilestoneResponse, PeriodRef


class PlanInitiativeResponse(InitiativeResponse):
    milestones: list[MilestoneResponse] = []


class PlanGoalResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: Optional[str] = None
    perspective: Optional[str] = None
    period: Optional[PeriodRef] = None
    parent_goal_id: Optional[uuid.UUID] = None
    scope: GoalScope
    owner: UserRef
    priority: str
    status: str
    version: int
    score_pct: Optional[float] = None
    computed_rag: Optional[str] = None
    latest_check_in: Optional[CheckInResponse] = None
    disagreement: bool = False
    kpis: list[ScorecardKpi] = []
    initiatives: list[PlanInitiativeResponse] = []
    children: list[PlanGoalResponse] = []


PlanGoalResponse.model_rebuild()


class PlanResponse(BaseModel):
    period: Optional[PeriodRef] = None
    goals: list[PlanGoalResponse]
