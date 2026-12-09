"""Software development (M7): requirements, backlog, sprints, releases & environments, Git PR links."""

import uuid
from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ItemType = Literal["requirement", "story", "bug", "chore"]
Priority = Literal["critical", "high", "medium", "low"]
RequirementStatus = Literal["backlog", "ready", "in_progress", "in_review", "done", "cancelled"]
PrStatus = Literal["open", "merged", "closed"]
SprintStatus = Literal["planned", "active", "completed", "cancelled"]
ReleaseEnv = Literal["dev", "staging", "uat", "production"]
ReleaseStatus = Literal["draft", "candidate", "released", "rolled_back", "cancelled"]


class DevSprintCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    name: str = Field(..., min_length=1, max_length=150)
    goal: Optional[str] = Field(None, max_length=5000)
    start_date: date
    end_date: date


class DevSprintUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=150)
    goal: Optional[str] = Field(None, max_length=5000)
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class DevSprintResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    name: str
    goal: Optional[str] = None
    start_date: date
    end_date: date
    status: str
    velocity_points: Optional[int] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class DevRequirementCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    sprint_id: Optional[uuid.UUID] = None
    item_type: ItemType = "requirement"
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    acceptance_criteria: Optional[str] = Field(None, max_length=10000)
    priority: Priority = "medium"
    story_points: Optional[int] = Field(None, ge=0, le=100)
    assignee_user_id: Optional[uuid.UUID] = None
    pr_url: Optional[str] = Field(None, max_length=500)
    pr_status: Optional[PrStatus] = None


class DevRequirementUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sprint_id: Optional[uuid.UUID] = None
    item_type: Optional[ItemType] = None
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    acceptance_criteria: Optional[str] = Field(None, max_length=10000)
    priority: Optional[Priority] = None
    story_points: Optional[int] = Field(None, ge=0, le=100)
    assignee_user_id: Optional[uuid.UUID] = None
    status: Optional[RequirementStatus] = None
    pr_url: Optional[str] = Field(None, max_length=500)
    pr_status: Optional[PrStatus] = None


class AssignSprintInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sprint_id: Optional[uuid.UUID] = None


class LinkPrInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_url: str = Field(..., min_length=1, max_length=500)
    pr_status: PrStatus = "open"


class DevRequirementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    sprint_id: Optional[uuid.UUID] = None
    req_key: str
    item_type: str
    title: str
    description: Optional[str] = None
    acceptance_criteria: Optional[str] = None
    priority: str
    story_points: Optional[int] = None
    assignee_user_id: Optional[uuid.UUID] = None
    pr_url: Optional[str] = None
    pr_status: Optional[str] = None
    status: str
    version: int
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class PrLinkItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(..., min_length=1, max_length=500)
    repo: Optional[str] = Field(None, max_length=120)
    pr_number: Optional[int] = Field(None, ge=1)
    title: Optional[str] = Field(None, max_length=255)


class DevReleaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    sprint_id: Optional[uuid.UUID] = None
    version_tag: str = Field(..., min_length=1, max_length=100)
    environment: ReleaseEnv = "staging"
    release_notes: Optional[str] = Field(None, max_length=20000)
    pr_links: list[PrLinkItem] = Field(default_factory=list, max_length=100)


class DevReleaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: Optional[ReleaseEnv] = None
    release_notes: Optional[str] = Field(None, max_length=20000)
    pr_links: Optional[list[PrLinkItem]] = Field(None, max_length=100)
    status: Optional[Literal["draft", "candidate", "cancelled"]] = None


class DevReleaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    sprint_id: Optional[uuid.UUID] = None
    version_tag: str
    environment: str
    release_notes: Optional[str] = None
    pr_links: list[dict[str, Any]]
    status: str
    deployed_by: Optional[uuid.UUID] = None
    deployed_at: Optional[datetime] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class DevSummaryResponse(BaseModel):
    total_requirements: int
    backlog_count: int
    in_progress_count: int
    done_count: int
    total_story_points: int
    active_sprints: int
    releases_count: int
    production_releases: int
