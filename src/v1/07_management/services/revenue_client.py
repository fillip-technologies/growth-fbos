"""
Logs approved meeting minutes as activities on Revenue's customer/sales timelines.
"""

from datetime import datetime
from typing import Any, Optional
import uuid

import httpx

from exceptions import UpstreamServiceUnavailableError
from services.identity_client import relayed_error

INTERNAL_ACTIVITIES_PATH = "/api/revenue/v1/internal/activities"


class RevenueActivityClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def log_meeting_activity(
        self,
        *,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        meeting_id: uuid.UUID,
        occurred_at: datetime,
        summary: str,
        owner_user_id: uuid.UUID,
        outcome: Optional[str] = None,
    ) -> Optional[uuid.UUID]:
        payload: dict[str, Any] = {
            "organization_id": str(organization_id),
            "subject": {"type": subject_type, "id": str(subject_id)},
            "activity_type": "meeting",
            "occurred_at": occurred_at.isoformat(),
            "summary": summary,
            "outcome": outcome,
            "meeting_id": str(meeting_id),
            "owner_user_id": str(owner_user_id),
            # Revenue derives the per-record source id when `meeting_id` is set.
            "source": {"type": "management.meeting", "id": str(meeting_id)},
        }
        try:
            response = await self._http.post(
                INTERNAL_ACTIVITIES_PATH, json=payload, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("revenue") from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("revenue")
        raw_id = response.json().get("id")
        return uuid.UUID(raw_id) if raw_id else None
