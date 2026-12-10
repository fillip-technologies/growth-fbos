from datetime import datetime
from typing import Any, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


class LinkedTaskSubject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(..., min_length=1, max_length=100)
    id: uuid.UUID


class LinkedChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1, max_length=500)
    mandatory: bool = True


class LinkedTaskUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    link_key: str = Field(..., min_length=1, max_length=255)
    event_key: Optional[str] = Field(default=None, max_length=100)
    title: str = Field(..., min_length=1, max_length=255)
    task_type_code: str = Field(default="task", min_length=1, max_length=100)
    subject: Optional[LinkedTaskSubject] = None
    owning_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict[str, Any]] = None
    due_at: Optional[datetime] = None
    due_in_days: Optional[int] = Field(default=None, ge=0, le=3650)
    description: Optional[str] = None
    priority: str = Field(default="p3", pattern="^p[1-4]$")
    created_by: Optional[uuid.UUID] = None
    checklist: list[LinkedChecklistItem] = Field(default_factory=list)


class LinkedTaskResult(BaseModel):
    created: bool
    skipped: bool = False
    reason: Optional[str] = None
    link_key: str
    task_id: Optional[uuid.UUID] = None
    code: Optional[str] = None
    status: Optional[str] = None
    assignee_user_id: Optional[uuid.UUID] = None


class LinkedTaskCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    link_key: str = Field(..., min_length=1, max_length=255)
    outcome: Optional[str] = Field(default=None, max_length=100)
    actor_user_id: Optional[uuid.UUID] = None
    note: Optional[str] = None


class LinkedTaskCloseResult(BaseModel):
    closed: bool
    already_closed: bool = False
    link_key: str
    task_id: Optional[uuid.UUID] = None
    status: Optional[str] = None
