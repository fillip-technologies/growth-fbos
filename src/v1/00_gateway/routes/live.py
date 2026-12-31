"""The live-updates WebSocket for browser tabs, and the internal call services report changes with."""
import asyncio
import contextlib
import json
import logging
import random
import secrets
from typing import Annotated, Optional
from urllib.parse import urlsplit
import uuid

from fastapi import APIRouter, Header, Request, WebSocket, WebSocketDisconnect, status

from config import settings
from dependencies import get_identity_client
from exceptions import AuthServiceUnavailableError, GatewayServiceError, PermissionDeniedError
from schemas.live import ServiceChanges
from services.identity_client import Actor, IdentityClient
from services.live_updates import Connection, LiveHub

logger = logging.getLogger("gateway.live")

router = APIRouter()

# Close codes the console acts on (shared/api/live.js).
CLOSE_SIGNED_OUT = 4401
CLOSE_ORIGIN = 4403
CLOSE_SWITCHED_OFF = 4404
CLOSE_FULL = 1013  # "try again later"

MAX_MESSAGE_CHARS = 8192
# Identity may be away this many checks in a row (a deploy) before its sockets are closed.
MAX_MISSED_CHECKS = 5


def origin_allowed(origin: Optional[str], host: Optional[str]) -> bool:
    """The page must come from this site itself, or from an origin LIVE_ALLOWED_ORIGINS lists."""
    if not origin:
        return False
    allowed = {item.strip().rstrip("/") for item in settings.live_allowed_origins.split(",") if item.strip()}
    return origin in allowed or (bool(host) and urlsplit(origin).netloc == host)


async def _companies(identity: IdentityClient, actor: Actor, authorization: str) -> frozenset[uuid.UUID]:
    """The companies the user may act in: their own, and for a client admin the client's others."""
    if not actor.acts_across_companies:
        return frozenset({actor.organization_id})
    organizations = await identity.client_organizations(authorization)
    return frozenset({actor.organization_id, *(organization.id for organization in organizations)})


async def _read_token(socket: WebSocket) -> Optional[str]:
    """The token of the next `{"type": "auth", "token": ...}` message; None for anything else."""
    text = await socket.receive_text()
    if len(text) > MAX_MESSAGE_CHARS:
        return None
    try:
        message = json.loads(text)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("type") != "auth":
        return None
    token = message.get("token")
    return token if isinstance(token, str) and token else None


class _Session:
    """One tab's signed-in connection: its newest token, checked with identity again and again."""

    def __init__(self, socket: WebSocket, hub: LiveHub, identity: IdentityClient, token: str) -> None:
        self._socket = socket
        self._hub = hub
        self._identity = identity
        self._token = token
        self.connection: Optional[Connection] = None

    async def check(self) -> None:
        """Raises identity's own error when the user may not be connected (any more)."""
        authorization = f"Bearer {self._token}"
        actor = await self._identity.resolve_actor(authorization)
        companies = await _companies(self._identity, actor, authorization)
        if self.connection is None:
            self.connection = Connection(self._socket, actor.user_id, companies)
            self._hub.join(self.connection)
        elif actor.user_id != self.connection.user_id:
            raise PermissionDeniedError("live")
        else:
            self._hub.move(self.connection, companies)

    async def keep_checking(self) -> None:
        """Returns when the user may no longer be connected: signed out, deactivated, token expired."""
        missed = 0
        while missed < MAX_MISSED_CHECKS:
            # Spread, so tabs that connected together (after a deploy) don't all ask at once.
            await asyncio.sleep(settings.live_check_seconds * random.uniform(0.8, 1.2))
            try:
                await self.check()
                missed = 0
            except GatewayServiceError as exc:
                if exc.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
                    return
                missed += 1  # identity couldn't answer; that says nothing about the user

    async def read_tokens(self) -> None:
        """Takes the tab's renewed tokens, answering each so the tab knows the connection lives; returns on
        any other message."""
        while token := await _read_token(self._socket):
            self._token = token
            await self._socket.send_json({"type": "ready"})


@router.websocket("/api/live/v1/ws")
async def live_updates(socket: WebSocket) -> None:
    # Accepted before it is refused: a browser only sees the close code of an accepted socket.
    await socket.accept()
    if not settings.live_updates_enabled:
        await socket.close(CLOSE_SWITCHED_OFF)
        return
    if not origin_allowed(socket.headers.get("origin"), socket.headers.get("host")):
        await socket.close(CLOSE_ORIGIN)
        return
    hub: LiveHub = socket.app.state.live_hub
    if hub.connection_count >= settings.live_max_connections:
        await socket.close(CLOSE_FULL)
        return

    session: Optional[_Session] = None
    tasks: list[asyncio.Task] = []
    try:
        token = await asyncio.wait_for(_read_token(socket), settings.live_sign_in_seconds)
        if token is None:
            await socket.close(CLOSE_SIGNED_OUT)
            return
        session = _Session(socket, hub, get_identity_client(socket.app.state.http_client), token)
        await session.check()
        await socket.send_json({"type": "ready"})
        tasks = [asyncio.create_task(session.read_tokens()), asyncio.create_task(session.keep_checking())]
        for task in tasks:
            task.add_done_callback(_read_result)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        await socket.close(CLOSE_SIGNED_OUT)
    except WebSocketDisconnect:
        pass  # the tab was closed
    except AuthServiceUnavailableError:
        await _close(socket, CLOSE_FULL)
    except (asyncio.TimeoutError, GatewayServiceError):
        await _close(socket, CLOSE_SIGNED_OUT)
    finally:
        if session is not None and session.connection is not None:
            hub.leave(session.connection)
        for task in tasks:
            task.cancel()


def _read_result(task: asyncio.Task) -> None:
    """Both tasks can end at once; asyncio would log the error of the one nobody asked."""
    if not task.cancelled():
        task.exception()


async def _close(socket: WebSocket, code: int) -> None:
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):  # already closed
        await socket.close(code)


@router.post("/internal/live/changes", status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
async def report_changes(
    body: ServiceChanges,
    request: Request,
    x_fbos_internal_token: Annotated[Optional[str], Header(alias="X-FBOS-Internal-Token")] = None,
) -> None:
    """Services report what they changed without a browser's write passing through the gateway."""
    expected = settings.internal_service_token
    if expected:
        if not x_fbos_internal_token or not secrets.compare_digest(x_fbos_internal_token, expected):
            raise PermissionDeniedError("internal")
    elif settings.app_env != "development":
        raise PermissionDeniedError("internal")
    if not settings.live_updates_enabled:
        return
    hub: LiveHub = request.app.state.live_hub
    for change in body.changes:
        hub.publish(change.organization_id or change.user_id, body.service, change.resources, body.age_ms / 1000)
