"""The team activity feed (GET /tasks/activity, services/task_activity.py)."""
import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel

from schemas.common import UserRef

ActivityKind = Literal[
    "created", "assigned", "started", "submitted", "completed", "sent_back", "cancelled", "status_changed", "commented"
]


class ActivityTaskRef(BaseModel):
    id: uuid.UUID
    code: str
    title: str


class ActivityItem(BaseModel):
    """One thing someone did on a task. `actor` is null when the system did it (a workflow, an SLA)."""

    id: str  # the event's own id, stable across pages
    at: datetime
    kind: ActivityKind
    actor: Optional[UserRef] = None
    task: ActivityTaskRef
    # Set for status changes (started, submitted, completed, sent_back, cancelled, status_changed).
    from_status: Optional[str] = None
    to_status: Optional[str] = None
    # Who was given the task (assigned).
    assignee: Optional[UserRef] = None
    # The note with a status change, a review's feedback, or the start of a comment.
    note: Optional[str] = None
