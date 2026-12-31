"""
Live updates: tells the gateway which tables this service changed, so open browser tabs read them again.

The gateway sees every write a browser makes, but not what a background job, a webhook or another
service changes here. So each committed transaction that changed rows is reported: the company, and the
tables' names ("work_units" goes out as "work-units"). Never the data, and never which record.

Fire-and-forget: a failure is only logged, and the tabs catch up on their next read. Does nothing until
started (GATEWAY_SERVICE_URL set), and in tests. The same file is in every service that has a database.
"""
import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from functools import wraps
import logging
import time
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BinaryExpression, BindParameter

logger = logging.getLogger("live_updates")

CHANGES_PATH = "/internal/live/changes"
# A job commits many times in a row: what it changed in this time goes out as one call.
COLLECT_SECONDS = 0.3
SEND_TIMEOUT_SECONDS = 3.0

# Bookkeeping no screen shows, and logs that reading a record writes to.
_LEFT_OUT = frozenset({
    "audit_anchors", "audit_events", "code_sequences", "credential_access_events", "delivery_attempts",
    "document_access_logs", "idempotency_keys", "outbox", "outbox_events", "platform_refresh_tokens",
    "processed_events", "refresh_tokens", "security_audit_logs", "sensitive_access_log",
})
_LEFT_OUT_ENDINGS = ("_counters", "_import_rows")

_KEY = "live_changes"  # in Session.info: {(organization_id or None, table, user_id or None)}
_reading: ContextVar[bool] = ContextVar("live_updates_reading", default=False)

_Change = tuple[Optional[uuid.UUID], str, Optional[uuid.UUID]]


def _uuid(value: Any) -> Optional[uuid.UUID]:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _never_fails(listener: Callable[..., None]) -> Callable[..., None]:
    """These run inside the service's own transactions: a mistake here must not undo or fail one."""

    @wraps(listener)
    def guarded(*args: Any, **kwargs: Any) -> None:
        try:
            listener(*args, **kwargs)
        except Exception:
            logger.exception("Live update not recorded")

    return guarded


class ReadRequestsMiddleware:
    """
    Marks GET requests, whose own small writes (a last-seen time, a missing default row) are not reported.
    Reporting them would make every open tab read again, which writes again, without end.
    """

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            await self._app(scope, receive, send)
            return
        mark = _reading.set(True)
        try:
            await self._app(scope, receive, send)
        finally:
            _reading.reset(mark)


class LiveUpdates:
    def __init__(self) -> None:
        self._http: Optional[httpx.AsyncClient] = None
        self._service = ""
        self._internal_token = ""
        self._personal: Mapping[str, str] = {}
        self._waiting: dict[tuple[str, uuid.UUID], set[str]] = {}  # by ("organization_id" or "user_id", its value)
        self._last_change = 0.0
        self._collecting = False
        self._tasks: set[asyncio.Task] = set()  # keep refs so tasks aren't garbage-collected

    def start(
        self, gateway_url: str, internal_token: str, service: str, personal: Optional[Mapping[str, str]] = None
    ) -> None:
        """`personal`: tables whose rows belong to one user, with the column that names them; only their tabs hear."""
        if not gateway_url or self._http is not None:
            return
        self._http = httpx.AsyncClient(base_url=gateway_url, timeout=SEND_TIMEOUT_SECONDS)
        self._service = service
        self._internal_token = internal_token
        self._personal = dict(personal or {})
        for name, listener in self._listeners():
            event.listen(Session, name, listener)

    async def stop(self) -> None:
        """Sends what is still waiting (shutdown)."""
        if self._http is None:
            return
        for name, listener in self._listeners():
            event.remove(Session, name, listener)
        await asyncio.gather(*self._tasks)
        await self._http.aclose()
        self._http = None

    def _listeners(self) -> tuple[tuple[str, Any], ...]:
        return (
            ("after_flush", self._after_flush),
            ("do_orm_execute", self._on_execute),
            ("after_commit", self._after_commit),
            ("after_rollback", self._after_rollback),
        )

    # --- Collecting, inside the transaction --------------------------------------------------

    def _note(self, session: Session, organization_id: Any, table: str, user_id: Any = None) -> None:
        if table in _LEFT_OUT or table.endswith(_LEFT_OUT_ENDINGS):
            return
        change: _Change = (_uuid(organization_id), table, _uuid(user_id))
        session.info.setdefault(_KEY, set()).add(change)

    @_never_fails
    def _after_flush(self, session: Session, _context: Any) -> None:
        changed = [row for row in session.dirty if session.is_modified(row)]
        for row in (*session.new, *session.deleted, *changed):
            table = getattr(row, "__tablename__", None)
            if table is None:
                continue
            # __dict__, not getattr: an expired column would need a query, which can't run here.
            values = row.__dict__
            organization_id = values.get("id") if table == "organizations" else values.get("organization_id")
            self._note(session, organization_id, table, values.get(self._personal.get(table, "")))

    @_never_fails
    def _on_execute(self, state: ORMExecuteState) -> None:
        """UPDATE, DELETE and INSERT statements, which never pass through a flush."""
        if not (state.is_update or state.is_delete or state.is_insert):
            return
        table = getattr(getattr(state.statement, "table", None), "name", None)
        if table is None:
            return
        wanted = {"organization_id", self._personal.get(table, "organization_id")}
        found = self._compared_values(getattr(state.statement, "whereclause", None), wanted)
        rows = state.parameters if isinstance(state.parameters, list) else [state.parameters or {}]
        for row in rows:
            values = {**found, **{column: row[column] for column in wanted if column in row}}
            self._note(state.session, values.get("organization_id"), table, values.get(self._personal.get(table, "")))

    @staticmethod
    def _compared_values(where: Any, columns: Iterable[str]) -> dict[str, Any]:
        """The values `columns` are compared with in a WHERE (`organization_id = :value`)."""
        found: dict[str, Any] = {}
        if where is None:
            return found
        for part in visitors.iterate(where):
            if isinstance(part, BinaryExpression) and isinstance(part.right, BindParameter):
                name = getattr(part.left, "name", None)
                if name in columns and getattr(part.operator, "__name__", "") == "eq":
                    found[name] = part.right.value
        return found

    def _after_rollback(self, session: Session) -> None:
        session.info.pop(_KEY, None)

    # --- Reporting, once it is saved ----------------------------------------------------------

    @_never_fails
    def _after_commit(self, session: Session) -> None:
        if session.in_nested_transaction():
            return  # a savepoint: nothing is saved yet
        changes: set[_Change] = session.info.pop(_KEY, set())
        if not changes or _reading.get() or self._http is None:
            return
        # A row that doesn't name its company (a line of an invoice) was saved with one that does.
        companies = {organization_id for organization_id, _, _ in changes if organization_id}
        for organization_id, table, user_id in changes:
            if table in self._personal:
                # Without its user it is dropped: better no message than one to the whole company.
                audiences = [("user_id", user_id)] if user_id else []
            else:
                audiences = [("organization_id", company) for company in ([organization_id] if organization_id else companies)]
            for audience in audiences:
                self._waiting.setdefault(audience, set()).add(table.replace("_", "-"))
        self._last_change = time.monotonic()
        if self._waiting and not self._collecting:
            task = asyncio.get_running_loop().create_task(self._send_later())
            self._collecting = True
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _send_later(self) -> None:
        await asyncio.sleep(COLLECT_SECONDS)
        waiting, self._waiting, self._collecting = self._waiting, {}, False
        body = {
            "service": self._service,
            "age_ms": int((time.monotonic() - self._last_change) * 1000),
            "changes": [
                {audience: str(value), "resources": sorted(tables)} for (audience, value), tables in waiting.items()
            ],
        }
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.post(CHANGES_PATH, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Live update not sent: %s", exc)
            return
        if response.status_code >= 400:
            logger.warning("Live update refused (%s): %s", response.status_code, response.text[:200])


live_updates = LiveUpdates()
