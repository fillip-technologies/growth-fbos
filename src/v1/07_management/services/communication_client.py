"""
In-app notifications and minutes emails via the Communication service.

Notification failures are logged and never fail a meeting operation; email sending
explicitly surfaces configuration (409 EMAIL_NOT_CONFIGURED) or upstream failures.
"""

import logging
from typing import Any, Optional
import uuid

import httpx

from exceptions import EmailNotConfiguredError, ManagementServiceError, UpstreamServiceUnavailableError
from services.identity_client import relayed_error

logger = logging.getLogger("management.communication")

NOTIFICATIONS_PATH = "/internal/notifications"
EMAIL_SENDER_PATH = "/internal/email-sender"
EMAILS_PATH = "/internal/emails"
_MAX_NOTIFICATION_RECIPIENTS = 200


class CommunicationClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def send_notification(
        self,
        *,
        organization_id: uuid.UUID,
        recipient_user_ids: list[uuid.UUID],
        event_type: str,
        title: str,
        body: Optional[str] = None,
        action_url: Optional[str] = None,
        subject_type: Optional[str] = None,
        subject_id: Optional[uuid.UUID] = None,
        source_event_id: Optional[uuid.UUID] = None,
        roles: Optional[dict[str, list[uuid.UUID]]] = None,
        data: Optional[dict[str, Any]] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> None:
        """
        Tells `recipient_user_ids` (always) and the people in `roles` (when the organization's setting for
        the event lists the role). `data`: the values a message template can use (scalars only).
        """
        unique_recipients = list(dict.fromkeys(recipient_user_ids))
        by_role = {
            role: list(dict.fromkeys(users)) for role, users in (roles or {}).items() if users
        }
        named_by_role = list(dict.fromkeys(uid for users in by_role.values() for uid in users))
        if not unique_recipients and not named_by_role:
            return
        headers = self._headers()
        # Always-sent people go in chunks of at most 200; the roles ride with the first chunk.
        for start in range(0, max(len(unique_recipients), 1), _MAX_NOTIFICATION_RECIPIENTS):
            chunk = unique_recipients[start : start + _MAX_NOTIFICATION_RECIPIENTS]
            payload: dict[str, Any] = {
                "organization_id": str(organization_id),
                "recipient_user_ids": [str(uid) for uid in chunk],
                "event_type": event_type,
                "title": title,
            }
            if by_role and start == 0:
                payload["recipients_by_role"] = {role: [str(uid) for uid in users] for role, users in by_role.items()}
            if data:
                payload["data"] = {k: v for k, v in data.items() if isinstance(v, (str, int, float, bool))}
            if actor_user_id is not None:
                payload["actor_user_id"] = str(actor_user_id)
            if body:
                payload["body"] = body
            if action_url:
                payload["action_url"] = action_url
            if subject_type and subject_id:
                payload["subject"] = {"type": subject_type, "id": str(subject_id)}
            if source_event_id is not None:
                payload["source_event_id"] = str(source_event_id)
            try:
                response = await self._http.post(NOTIFICATIONS_PATH, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                logger.warning("Communication unreachable sending %s: %s", event_type, exc)
                return
            if response.status_code >= 400:
                logger.warning(
                    "Communication rejected notification %s (%s): %s",
                    event_type,
                    response.status_code,
                    response.text[:200],
                )

    async def email_sender(self, *, organization_id: uuid.UUID, user_id: uuid.UUID) -> dict[str, Any]:
        params = {
            "organization_id": str(organization_id),
            "user_id": str(user_id),
            "can_use_any": False,
        }
        try:
            response = await self._http.get(EMAIL_SENDER_PATH, params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("communication") from exc
        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("communication")
        return response.json()

    async def send_email(
        self,
        *,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        to: list[str],
        subject: str,
        text: str,
        attachments: list[dict[str, str]],
        source: str = "management.meeting_minutes",
    ) -> dict[str, Any]:
        payload = {
            "organization_id": str(organization_id),
            "user_id": str(user_id),
            "source": source,
            "to": to,
            "subject": subject,
            "text": text,
            "attachments": attachments,
            "can_use_any": False,
        }
        try:
            response = await self._http.post(EMAILS_PATH, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("communication") from exc
        if response.status_code >= 400:
            relayed: Optional[ManagementServiceError] = relayed_error(response) if response.status_code < 500 else None
            if relayed is not None and relayed.code in {"MAIL_ACCOUNT_REQUIRED", "MAIL_NOT_CONFIGURED"}:
                raise EmailNotConfiguredError()
            if response.status_code == 503:
                try:
                    code = response.json().get("detail", {}).get("code")
                    if code == "MAIL_NOT_CONFIGURED":
                        raise EmailNotConfiguredError()
                except ValueError:
                    pass
            raise relayed or UpstreamServiceUnavailableError("communication")
        return response.json()
