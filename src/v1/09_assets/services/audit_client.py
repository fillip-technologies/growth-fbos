"""
Recording actions in the audit trail, through insight's /internal/audit-events (gap plan F3).

Fire-and-forget, like notifications: called after the change is committed, sent in the background
with a short timeout, and a failure is only logged, so it never fails the person's action. Does
nothing until started (AUDIT_ENABLED), and in tests. Matches `10_people/services/audit_client.py`
(including `stage()` for transaction-bound post-commit sending), differing from `01_identity` and
`04_control` which only call `record()` directly.
"""

import asyncio
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any, Optional
import uuid

import httpx

logger = logging.getLogger("audit")

AUDIT_PATH = "/internal/audit-events"


class AuditClient:
    def __init__(self) -> None:
        self._http: Optional[httpx.AsyncClient] = None
        self._internal_token = ""
        self._source = ""
        self._tasks: set[asyncio.Task] = set()  # keep refs so tasks aren't garbage-collected

    def start(self, http: httpx.AsyncClient, internal_token: str, source_service: str) -> None:
        self._http = http
        self._internal_token = internal_token
        self._source = source_service

    def stop(self) -> None:
        self._http = None

    def record(
        self,
        organization_id: uuid.UUID,
        *,
        category: str,
        event_type: str,
        action: str,
        subject_type: str,
        subject_id: Optional[uuid.UUID] = None,
        subject_label: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_name: Optional[str] = None,
        actor_type: str = "user",
        changes: Iterable[tuple[str, Any, Any]] = (),
        severity: str = "info",
        event_id: Optional[uuid.UUID] = None,
    ) -> None:
        """`changes` are (field, old, new). Give `event_id` when a retry could record the same action
        twice (insight stores an id once)."""
        if self._http is None:
            return
        event = {
            "id": str(event_id or uuid.uuid4()),
            "organization_id": str(organization_id),
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "category": category,
            "source_service": self._source,
            "event_type": event_type,
            "action": action,
            "actor_type": actor_type,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_name": actor_name,
            "subject_type": subject_type,
            "subject_id": str(subject_id) if subject_id else None,
            "subject_label": subject_label[:255] if subject_label else None,
            "changes": [{"field": f, "old": _plain(old), "new": _plain(new)} for f, old, new in changes],
            "severity": severity,
        }
        task = asyncio.get_running_loop().create_task(self._send(self._http, event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, http: httpx.AsyncClient, event: dict[str, Any]) -> None:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await http.post(AUDIT_PATH, json={"events": [event]}, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Audit event %s not recorded: %s", event["event_type"], exc)
            return
        if response.status_code >= 400:
            logger.warning("Audit event %s refused (%s): %s", event["event_type"], response.status_code, response.text[:300])

    async def drain(self) -> None:
        """Waits for events still being sent (shutdown, tests)."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


audit_client = AuditClient()


# Assets records vault actions inside a transaction (the access log is written with the change).
# `stage` keeps the event on the session; it is sent when that session's outermost transaction
# commits, and dropped when it ends any other way (rollback, close), so nothing is recorded for a
# change that was not saved.
_STAGED = "audit_events"


def stage(session, organization_id: uuid.UUID, **event: Any) -> None:
    """`session` is the AsyncSession (or its sync Session) the change is written in."""
    sync = getattr(session, "sync_session", session)
    if sync.get_transaction() is None:
        # Session.rollback() is a pass-through with no transaction open; begin one so the event
        # is tied to a transaction whose end we see.
        sync.begin()
    sync.info.setdefault(_STAGED, []).append((organization_id, event))


def _send_staged(sync_session) -> None:
    if sync_session.in_nested_transaction():
        return  # a savepoint released; the outer transaction can still roll back
    for organization_id, event in sync_session.info.pop(_STAGED, []):
        audit_client.record(organization_id, **event)


def _drop_staged(sync_session, transaction) -> None:
    # Runs after after_commit for a commit (already sent), and alone for a rollback or close.
    # A savepoint ending leaves the outer change (and its events) to commit or not.
    if transaction.parent is None:
        sync_session.info.pop(_STAGED, None)


def _listen() -> None:
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import Session

    if not sa_event.contains(Session, "after_commit", _send_staged):
        sa_event.listen(Session, "after_commit", _send_staged)
        sa_event.listen(Session, "after_transaction_end", _drop_staged)


_listen()
