"""Small internal client for People's count of active workers without a login."""

import logging
import uuid
from typing import Optional

import httpx

logger = logging.getLogger("communication.people_client")

WITHOUT_LOGIN_COUNT_PATH = "/api/people/v1/internal/workers/without-login-count"


class PeopleClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def without_login_count(
        self,
        organization_id: uuid.UUID,
        unit_ids: Optional[list[uuid.UUID]] = None,
    ) -> Optional[int]:
        """Count active workers without a login; returns None when People cannot be reached."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params += [("unit_id", str(uid)) for uid in dict.fromkeys(unit_ids or ())]
        try:
            response = await self._http.get(WITHOUT_LOGIN_COUNT_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("People without-login count unavailable: %s", exc)
            return None
        if response.status_code >= 400:
            logger.warning("People without-login count refused (%s): %s", response.status_code, response.text[:200])
            return None
        try:
            return int(response.json()["count"])
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("People without-login count unreadable: %s", exc)
            return None
