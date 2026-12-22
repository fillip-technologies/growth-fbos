import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel


class DeliveryResponse(BaseModel):
    """One message to one recipient on one channel. A customer's email or phone is masked."""

    id: uuid.UUID
    notification_id: uuid.UUID
    event_type: str
    title: Optional[str]
    # Where the notice points inside FBOS (a task, a meeting, a lead...): always a path, never a full URL.
    action_url: Optional[str]
    channel_type: str
    recipient_type: str
    user_id: Optional[uuid.UUID]
    address: str
    status: str
    attempts: int
    last_error: Optional[str]
    fallback_of_id: Optional[uuid.UUID]
    created_at: datetime
    sent_at: Optional[datetime]
    delivered_at: Optional[datetime]


class DeliveryPage(BaseModel):
    data: list[DeliveryResponse]
    has_more: bool
    limit: int
    offset: int
    # Every delivery that matches the filters, on all pages.
    total: int = 0
