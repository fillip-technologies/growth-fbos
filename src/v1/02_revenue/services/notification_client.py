"""
Notifications through the communication service (it decides channels and people from the
organization's settings; this only says what happened).

Fire-and-forget: a notification is raised after the business change is committed, sent in
the background with a short timeout, and a failure is only logged. The API call it follows
never waits for it or fails because of it.
"""

import asyncio
from collections.abc import Iterable, Mapping
import logging
from typing import Any, Optional
import uuid

import httpx

from services.identity_client import Actor

logger = logging.getLogger("revenue.notifications")

NOTIFICATIONS_PATH = "/internal/notifications"


class NotificationClient:
    def __init__(self) -> None:
        self._http: Optional[httpx.AsyncClient] = None
        self._internal_token = ""
        self._tasks: set[asyncio.Task] = set()  # keep refs so tasks aren't garbage-collected

    def start(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def stop(self) -> None:
        self._http = None

    def notify(
        self,
        actor: Actor,
        recipient_ids: Iterable[Optional[uuid.UUID]],
        *,
        event_type: str,
        title: str,
        body: str,
        action_url: str,
        subject_type: str,
        subject_id: uuid.UUID,
        urgency: str = "normal",
        roles: Optional[Mapping[str, Iterable[Optional[uuid.UUID]]]] = None,
        data: Optional[Mapping[str, Any]] = None,
        send_if_nobody_named: bool = False,
        customer: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """
        Tells `recipient_ids` (always) and the people in `roles` (when the organization's setting for
        the event lists the role) about something `actor` did in their organization. Nobody is
        told about their own action. Does nothing while the client is not started
        (COMMUNICATION_SERVICE_URL unset, or in tests).
        """
        self.send(
            actor.organization_id,
            [user_id for user_id in recipient_ids if user_id != actor.user_id],
            event_type=event_type, title=title, body=body, action_url=action_url,
            subject_type=subject_type, subject_id=subject_id, urgency=urgency,
            roles={role: [u for u in users if u != actor.user_id] for role, users in (roles or {}).items()},
            actor_user_id=actor.user_id,
            data={"actor_name": actor.name, **(data or {})},
            send_if_nobody_named=send_if_nobody_named,
            customer=customer,
        )

    def send(
        self,
        organization_id: uuid.UUID,
        recipient_ids: Iterable[Optional[uuid.UUID]],
        *,
        event_type: str,
        title: str,
        body: str,
        action_url: str,
        subject_type: str,
        subject_id: uuid.UUID,
        urgency: str = "normal",
        roles: Optional[Mapping[str, Iterable[Optional[uuid.UUID]]]] = None,
        data: Optional[Mapping[str, Any]] = None,
        actor_user_id: Optional[uuid.UUID] = None,
        send_if_nobody_named: bool = False,
        customer: Optional[Mapping[str, Any]] = None,
        source_event_id: Optional[uuid.UUID] = None,
    ) -> None:
        """
        Tells `recipient_ids` (always) and the people in `roles` about something that happened in their organization without a
        person doing it here (another service's event). Does nothing while the client is not started.
        """
        recipients = sorted({str(user_id) for user_id in recipient_ids if user_id})
        by_role = {
            role: sorted({str(user_id) for user_id in users if user_id}) for role, users in (roles or {}).items()
        }
        if not send_if_nobody_named:
            by_role = {role: ids for role, ids in by_role.items() if ids}
        # `send_if_nobody_named`: communication adds people itself (the admins role), so the event goes
        # even when nobody is left to name here (the owner is the one who acted).
        who = {key: value for key, value in (customer or {}).items() if value}  # name / email / phone of the customer
        if not (recipients or any(by_role.values()) or (send_if_nobody_named and by_role) or who) or self._http is None:
            return
        payload = {
            "organization_id": str(organization_id),
            "recipient_user_ids": recipients,
            "recipients_by_role": by_role,
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
            "data": {key: value for key, value in (data or {}).items() if isinstance(value, (str, int, float, bool))},
            "event_type": event_type,
            "title": title,
            "body": body,
            "action_url": action_url,
            "subject": {"type": subject_type, "id": str(subject_id)},
            "urgency": urgency,
            "source_event_id": str(source_event_id or uuid.uuid4()),
        }
        if who:
            payload["customer"] = who
        task = asyncio.get_running_loop().create_task(self._send(self._http, payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, http: httpx.AsyncClient, payload: dict[str, Any]) -> None:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await http.post(NOTIFICATIONS_PATH, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Notification %s not sent: %s", payload["event_type"], exc)
            return
        if response.status_code >= 400:
            logger.warning(
                "Notification %s refused (%s): %s", payload["event_type"], response.status_code, response.text[:300]
            )

    async def drain(self) -> None:
        """Waits for notifications still being sent (shutdown, tests)."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


notification_client = NotificationClient()
