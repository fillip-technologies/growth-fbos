"""The one approvals inbox (gap plan C4.1, request R4)."""
from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel

SourceStatus = Literal["ok", "no_access", "unavailable"]


class PersonRef(BaseModel):
    id: uuid.UUID
    name: Optional[str] = None


class InboxRow(BaseModel):
    # approval: one of control's requests (leave, expense, quotation, budget, KPI target);
    # task_review: a task waiting for the caller's check; role_change: a role change step.
    source: Literal["approval", "task_review", "role_change"]
    kind: str  # e.g. revenue.quotation, people.leave_request, delivery.task, people.role_change
    id: uuid.UUID  # the approval request, the task, or the role change
    subject_id: uuid.UUID
    title: str
    requested_by: Optional[PersonRef] = None
    requested_at: datetime
    amount: Optional[float] = None
    currency: Optional[str] = None
    # Send it as If-Match / subject_version when deciding.
    version: Optional[str] = None
    step: Optional[str] = None
    link: str  # the screen where it is decided


class InboxSources(BaseModel):
    approvals: SourceStatus
    task_reviews: SourceStatus
    role_changes: SourceStatus


class Inbox(BaseModel):
    data: list[InboxRow]
    total: int  # everything waiting on the caller from every source that answered
    limit: int
    offset: int
    sources: InboxSources
