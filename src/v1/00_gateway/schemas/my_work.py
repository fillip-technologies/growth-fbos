"""Unified My Work list combining open tasks, pending Control approvals, and Delivery task reviews (T5-5 / W-T1)."""

from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.inbox import PersonRef, SourceStatus

MyWorkSource = Literal["sales", "hiring", "projects", "decisions"]


class MyWorkItem(BaseModel):
    kind: str  # delivery.task, delivery.task_review, finance.expense, people.leave_request, etc.
    source: MyWorkSource
    id: uuid.UUID
    subject_type: str
    subject_id: uuid.UUID
    code: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    title: str
    due: Optional[datetime] = None
    requested_at: Optional[datetime] = None
    requested_by: Optional[PersonRef] = None
    amount: Optional[float] = None
    currency: Optional[str] = None
    version: Optional[str] = None
    step: Optional[str] = None
    link: str
    record_link: Optional[str] = None
    record_label: Optional[str] = None
    can_decide: bool = False


class MyWorkCounts(BaseModel):
    all: int = 0
    sales: int = 0
    hiring: int = 0
    projects: int = 0
    decisions: int = 0


class MyWorkSources(BaseModel):
    tasks: SourceStatus
    approvals: SourceStatus
    task_reviews: SourceStatus
    role_changes: SourceStatus


class MyWorkResponse(BaseModel):
    data: list[MyWorkItem]
    total: int
    limit: int
    offset: int
    counts: MyWorkCounts = Field(default_factory=MyWorkCounts)
    sources: MyWorkSources
