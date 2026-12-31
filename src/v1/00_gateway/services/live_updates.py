"""
Live updates: tells open browser tabs which kind of thing changed, so they read it again.

A tab holds one WebSocket (routes/live.py). When a write goes through the proxy, or a service
reports a change of its own, the tabs of that company get `{"service": "delivery", "resource":
"tasks"}`: never the data, and never which record. What a person may see is still decided by the
normal API call their tab makes next.

Changes are collected for LIVE_BATCH_SECONDS and sent as one message, so a burst (an import, a
background job) costs one refresh. The rooms live in this process's memory: right for one gateway
process; several would need Redis between them.
"""
import asyncio
import base64
import binascii
from dataclasses import dataclass, field
import json
import logging
import re
import time
from typing import Any, Iterable, Optional, Protocol
import uuid

logger = logging.getLogger("gateway.live")

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# A client that doesn't take a message in this long is dropped (its tab reconnects and catches up).
SEND_TIMEOUT_SECONDS = 5.0

_RECORD_ID = re.compile(r"^(\d+|[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12})$", re.IGNORECASE)
_RESOURCE = re.compile(r"^[a-z][a-z-]{0,48}$")

# First path parts that only group others (/banking/transactions): the next part names the resource.
_GROUPS = frozenset({
    "approvals", "banking", "compliance", "dev", "infra", "leaves", "overtime", "payroll", "qa", "tax",
    "training", "vault", "workflow",
})
# POSTs that only read or calculate: the last path part.
_READS_SENT_AS_POST = frozenset({
    "audience-preview", "calculations", "check", "enrichment-preview", "preview", "role-change-previews", "test",
    "validate",
})
# Sign-in calls, and things only their own user sees (the service reports those itself, to that user).
_LEFT_OUT = frozenset({
    ("identity", "auth"), ("communication", "device-tokens"), ("communication", "inbox"),
    ("communication", "preferences"),
})


def changed_resources(service: str, path: str) -> list[str]:
    """
    What a write to `/api/<service>/<path>` changed, as resource names from the path: the first part
    (and the second, below a group), then the part after each record id. Other parts can be a record's
    own code (`templates/seo-basic`), which is company data, so they are left out.
    """
    parts = [part for part in path.split("/") if part]
    if parts and re.fullmatch(r"v\d+", parts[0]):
        parts = parts[1:]
    if not parts or (service, parts[0]) in _LEFT_OUT or parts[-1] in _READS_SENT_AS_POST:
        return []
    named = [parts[0]]
    if parts[0] in _GROUPS:
        named += parts[1:2]
    named += [part for before, part in zip(parts, parts[1:]) if _RECORD_ID.match(before)]
    return list(dict.fromkeys(part for part in named if _RESOURCE.match(part)))


def _uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def written_organization(authorization: Optional[str], organization_header: Optional[str]) -> Optional[uuid.UUID]:
    """
    The company a write acted in: X-Organization-Id, else the token's own company. Only asked after the
    service accepted the request, so the token has been checked there and is only read here.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return None
    if organization_header:
        return _uuid(organization_header)
    try:
        payload = authorization.removeprefix("Bearer ").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return None
    return _uuid(claims.get("org_id")) if isinstance(claims, dict) else None


class Socket(Protocol):
    async def send_json(self, data: Any) -> None: ...

    async def close(self, code: int = 1000, reason: Optional[str] = None) -> None: ...


@dataclass(eq=False)
class Connection:
    socket: Socket
    user_id: uuid.UUID
    organization_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)

    @property
    def rooms(self) -> frozenset[uuid.UUID]:
        """Each company the user may act in, and the user's own room for things only they see."""
        return self.organization_ids | {self.user_id}


@dataclass
class _Batch:
    """One room's changes waiting to be sent, as (service, resource)."""

    changes: set[tuple[str, str]] = field(default_factory=set)
    last_change: float = 0.0


class LiveHub:
    """The open connections, by room (a company or a user), and the changes waiting to be told to them."""

    def __init__(self, batch_seconds: float) -> None:
        self._batch_seconds = batch_seconds
        self._rooms: dict[uuid.UUID, set[Connection]] = {}
        self._connections: set[Connection] = set()
        self._waiting: dict[uuid.UUID, _Batch] = {}
        self._tasks: set[asyncio.Task] = set()  # keep refs so tasks aren't garbage-collected

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    def join(self, connection: Connection) -> None:
        self._connections.add(connection)
        for room_id in connection.rooms:
            self._rooms.setdefault(room_id, set()).add(connection)

    def leave(self, connection: Connection) -> None:
        self._connections.discard(connection)
        for room_id in connection.rooms:
            room = self._rooms.get(room_id)
            if room is None:
                continue
            room.discard(connection)
            if not room:
                del self._rooms[room_id]

    def move(self, connection: Connection, organization_ids: frozenset[uuid.UUID]) -> None:
        """The companies the user may act in changed."""
        if organization_ids == connection.organization_ids:
            return
        self.leave(connection)
        connection.organization_ids = organization_ids
        self.join(connection)

    def publish(
        self,
        room_id: uuid.UUID,
        service: str,
        resources: Iterable[str],
        age_seconds: float = 0.0,
    ) -> None:
        """Tell the tabs of a company, or of one user, that `resources` changed."""
        if room_id not in self._rooms:
            return
        changes = {(service, resource) for resource in resources if _RESOURCE.match(resource)}
        if not changes:
            return
        batch = self._waiting.get(room_id)
        if batch is None:
            batch = self._waiting[room_id] = _Batch()
            task = asyncio.get_running_loop().create_task(self._send_later(room_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        batch.changes |= changes
        batch.last_change = max(batch.last_change, time.monotonic() - max(0.0, age_seconds))

    async def _send_later(self, room_id: uuid.UUID) -> None:
        await asyncio.sleep(self._batch_seconds)
        batch = self._waiting.pop(room_id)
        # How long ago the last of these happened: a tab skips what it has read since then.
        age_ms = int((time.monotonic() - batch.last_change) * 1000)
        changes = [{"service": service, "resource": resource} for service, resource in sorted(batch.changes)]
        sends = []
        for connection in tuple(self._rooms.get(room_id, ())):
            company = None if room_id == connection.user_id else str(room_id)
            message = {"type": "changed", "organization_id": company, "age_ms": age_ms, "changes": changes}
            sends.append(self._send(connection, message))
        await asyncio.gather(*sends)

    async def _send(self, connection: Connection, message: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(connection.socket.send_json(message), SEND_TIMEOUT_SECONDS)
        except Exception as exc:  # whatever is wrong with one socket must not stop the others
            logger.info("Live connection dropped: %s", type(exc).__name__)
            self.leave(connection)
            try:
                await asyncio.wait_for(connection.socket.close(1011), 1.0)
            except Exception:
                pass  # already gone

    async def stop(self) -> None:
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
