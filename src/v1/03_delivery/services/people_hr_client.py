"""Lookup budgeted-position holders in the people service for role-based task assignment (S6-3)."""

from typing import Optional
import uuid

import httpx

POSITION_HOLDERS_PATH = "/api/people/v1/internal/positions/{position_id}/holders"


class PeopleHrClient:
    def __init__(self, http: Optional[httpx.AsyncClient], internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def position_holders(self, organization_id: uuid.UUID, position_id: uuid.UUID) -> list[uuid.UUID]:
        """Active login user ids holding `position_id`, primary post first."""
        if self._http is None:
            return []
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                POSITION_HOLDERS_PATH.format(position_id=position_id),
                params={"organization_id": str(organization_id)},
                headers=headers,
            )
        except httpx.HTTPError:
            return []
        if response.status_code >= 400:
            return []
        try:
            return [uuid.UUID(row["user_id"]) for row in response.json().get("data", []) if row.get("user_id")]
        except (ValueError, KeyError, TypeError):
            return []
