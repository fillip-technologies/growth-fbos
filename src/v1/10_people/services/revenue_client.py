"""The company letterhead, kept by the CRM and read through its internal routes, for HR letters."""

from typing import Optional
import uuid

import httpx

from exceptions import LetterheadUnavailableError

LETTERHEAD_PATH = "/api/revenue/v1/internal/letterhead/images"


class RevenueClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def letterhead_images(self, organization_id: uuid.UUID) -> Optional[dict]:
        """
        `{header: {uri, ratio}|null, footer: ...}`; None when the company has not uploaded any. Raises when it
        cannot be read, so a letter never goes out without the letterhead the company has.
        """
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(LETTERHEAD_PATH, params={"organization_id": str(organization_id)}, headers=headers)
        except httpx.HTTPError as exc:
            raise LetterheadUnavailableError() from exc
        if response.status_code >= 400:
            raise LetterheadUnavailableError()
        return response.json() or None
