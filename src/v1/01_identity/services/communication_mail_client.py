"""
Internal client for routing Identity transactional email through Communication's
Mail Controller default company account, with graceful fallback to local SMTP.
"""

import logging
from typing import Any, Optional

import httpx

logger = logging.getLogger("identity.communication_mail")

EMAIL_PATH = "/internal/emails"


def _error_code(response: httpx.Response) -> Optional[str]:
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, dict) and isinstance(detail.get("code"), str):
            return detail["code"]
    return None


class CommunicationMailClient:
    def __init__(self) -> None:
        self._http: Optional[httpx.AsyncClient] = None
        self._internal_token = ""

    def start(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def stop(self) -> None:
        self._http = None

    async def send(self, email: dict[str, Any]) -> Optional[str]:
        """Deliver an email via Communication; never raises and never logs bodies or tokens."""
        if self._http is None:
            return None
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        source = email.get("source")
        org_id = email.get("organization_id")
        try:
            response = await self._http.post(EMAIL_PATH, json=email, headers=headers)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Communication mail request failed (source=%s, organization_id=%s): %s",
                source,
                org_id,
                type(exc).__name__,
            )
            return "failed"

        if response.status_code == 201:
            logger.info(
                "Communication mail sent (status=%s, source=%s, organization_id=%s)",
                response.status_code,
                source,
                org_id,
            )
            return "sent"

        code = _error_code(response)
        if response.status_code == 422 and code == "MAIL_ACCOUNT_REQUIRED":
            logger.info(
                "Communication mail returned status=%s code=%s (source=%s, organization_id=%s)",
                response.status_code,
                code,
                source,
                org_id,
            )
            return "no_account"

        logger.warning(
            "Communication mail failed (status=%s, code=%s, source=%s, organization_id=%s)",
            response.status_code,
            code,
            source,
            org_id,
        )
        return "failed"


communication_mail_client = CommunicationMailClient()
