"""
Emails to customers, sent through communication's `/internal/emails` (Money plan step 7.7, P7-a).

Like Revenue's quotation emails, this waits for the answer: the person sending must know whether
the mail left, and the email is only recorded once it has. Switches to `finance.invoice.*`
notification events once those reach main (open item).

The app's client is kept here (`start` in main.py's lifespan, `current()` where it is needed), the
way `services/revenue_client.py` keeps the CRM's. Tests `start` a fake.
"""
import logging
from typing import Any, Optional
import uuid

import httpx

from config import settings
from exceptions import FinanceServiceError, MailUnavailableError

logger = logging.getLogger("finance.mail_client")

EMAILS_PATH = "/internal/emails"
SENDER_PATH = "/internal/email-sender"
SENDER_FALLBACK: dict[str, Any] = {
    "address": None,
    "name": "",
    "enabled": False,
    "accounts": [],
    "default_account_id": None,
}


def _relayed_error(response: httpx.Response) -> Optional[FinanceServiceError]:
    """Communication's own 4xx reason (not set up, address refused...) passed on with its code."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    problem = body["detail"] if isinstance(body.get("detail"), dict) else body
    code = problem.get("code")
    if not isinstance(code, str):
        return None
    detail = problem.get("detail")
    message = problem.get("message") or (detail if isinstance(detail, str) else code)
    return FinanceServiceError(response.status_code, code, str(message))


class MailClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def sender(self, organization_id: uuid.UUID, user_id: uuid.UUID, can_use_any: bool) -> dict[str, Any]:
        """{address, name, enabled, accounts, default_account_id}; 'not set up' when unreachable."""
        params = {"organization_id": str(organization_id), "user_id": str(user_id), "can_use_any": can_use_any}
        try:
            response = await self._http.get(SENDER_PATH, params=params, headers=self._headers())
        except httpx.HTTPError as error:
            logger.warning("Mail sender lookup failed: %s", error)
            return dict(SENDER_FALLBACK)
        if response.status_code >= 400:
            return dict(SENDER_FALLBACK)
        return response.json()

    async def send(self, email: dict[str, Any]) -> dict[str, Any]:
        """Sends `email` (communication's EmailCreate); raises when it wasn't sent."""
        try:
            response = await self._http.post(
                EMAILS_PATH, json=email, headers=self._headers(), timeout=settings.mail_timeout_seconds
            )
        except httpx.HTTPError as error:
            logger.warning("Mail service unreachable: %s", error)
            never_left = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
            raise MailUnavailableError(maybe_sent=not never_left) from error
        if response.status_code >= 500:
            # 502 and 503 are communication saying the mail server never took it.
            raise MailUnavailableError(maybe_sent=response.status_code in (500, 504))
        if response.status_code >= 400:
            raise _relayed_error(response) or MailUnavailableError()
        return response.json()


_current: Optional[MailClient] = None


def start(client: Optional[MailClient]) -> None:
    global _current
    _current = client


def stop() -> None:
    start(None)


def current() -> Optional[MailClient]:
    return _current
