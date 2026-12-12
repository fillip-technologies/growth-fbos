"""
Creates and closes linked tasks in Delivery for meeting action items.
"""

from datetime import datetime
from typing import Any, Optional
import uuid

import httpx

from exceptions import UpstreamServiceUnavailableError
from services.identity_client import relayed_error

LINKED_TASKS_PATH = "/api/delivery/v1/internal/linked-tasks"
LINKED_TASKS_CLOSE_PATH = "/api/delivery/v1/internal/linked-tasks/close"


class DeliveryClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def upsert_linked_task(
        self,
        *,
        organization_id: uuid.UUID,
        link_key: str,
        title: str,
        subject_type: str,
        subject_id: uuid.UUID,
        assignee_user_id: Optional[uuid.UUID],
        due_at: Optional[datetime],
        description: Optional[str],
        priority: str,
        created_by: Optional[uuid.UUID],
        task_type_code: str = "task",
    ) -> Optional[uuid.UUID]:
        payload: dict[str, Any] = {
            "organization_id": str(organization_id),
            "link_key": link_key,
            "title": title[:255],
            "task_type_code": task_type_code,
            "subject": {"type": subject_type, "id": str(subject_id)},
            "assignee_user_id": str(assignee_user_id) if assignee_user_id else None,
            "due_at": due_at.isoformat() if due_at else None,
            "description": description,
            "priority": priority,
            "created_by": str(created_by) if created_by else None,
        }
        try:
            response = await self._http.post(LINKED_TASKS_PATH, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("delivery") from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("delivery")
        raw_id = response.json().get("task_id")
        return uuid.UUID(raw_id) if raw_id else None

    async def close_linked_task(
        self,
        *,
        organization_id: uuid.UUID,
        link_key: str,
        outcome: str = "cancelled",
        actor_user_id: Optional[uuid.UUID] = None,
        note: Optional[str] = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "organization_id": str(organization_id),
            "link_key": link_key,
            "outcome": outcome,
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
            "note": note,
        }
        try:
            response = await self._http.post(LINKED_TASKS_CLOSE_PATH, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("delivery") from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("delivery")
        return bool(response.json().get("closed"))
