from datetime import datetime
from typing import Any, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import UserRef


class AutomaticTaskRuleConfig(BaseModel):
    enabled: bool = True
    due_in_days: Optional[int] = Field(default=None, ge=0, le=3650)
    assignee_rule: Optional[dict[str, Any]] = None


class AutomaticTaskRulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = None
    due_in_days: Optional[int] = Field(default=None, ge=0, le=3650)
    assignee_rule: Optional[dict[str, Any]] = None


class AutomaticTaskEventCatalogItem(BaseModel):
    key: str
    area: str
    label: str
    description: str
    default_due_in_days: Optional[int] = None
    default_assignee_label: str
    default_assignee_rule: Optional[dict[str, Any]] = None


class DeliverySettingsResponse(BaseModel):
    """The organization's delivery settings (models/settings.py says what each one does)."""

    team_assignment_only: bool
    team_visibility: bool
    team_alerts: bool
    working_hours: bool
    revenue_activities: bool
    billing_milestones: bool = False
    maker_checker: bool = False
    rework_to_previous: bool = False
    automatic_tasks: dict[str, AutomaticTaskRuleConfig] = Field(default_factory=dict)
    automatic_task_catalog: list[AutomaticTaskEventCatalogItem] = Field(default_factory=list)
    # 0 while every setting is still at its default; send it back as If-Match to change them.
    version: int
    updated_at: Optional[datetime] = None
    updated_by: Optional[UserRef] = None


class DeliverySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_assignment_only: Optional[bool] = None
    team_visibility: Optional[bool] = None
    team_alerts: Optional[bool] = None
    working_hours: Optional[bool] = None
    revenue_activities: Optional[bool] = None
    billing_milestones: Optional[bool] = None
    maker_checker: Optional[bool] = None
    rework_to_previous: Optional[bool] = None
    automatic_tasks: Optional[dict[str, AutomaticTaskRulePatch]] = None


class AssignablePerson(BaseModel):
    id: uuid.UUID
    name: str
    # Belongs to the team asked about (identity's rule); listed first.
    in_unit: bool


class AssignablePeopleResponse(BaseModel):
    """Who may be given the team's work, by name."""

    data: list[AssignablePerson]
    # True when the organization assigns only within the team: `data` is then just its people.
    team_only: bool
