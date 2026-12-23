import secrets
import uuid
from typing import Annotated, Awaitable, Callable, Optional

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.session import get_db
from exceptions import AuthenticationRequiredError, IdempotencyKeyRequiredError, PermissionDeniedError
from services.control_client import ControlClient
from services.delivery_client import DeliveryClient
from services.identity_client import Actor, IdentityClient
from services.razorpay_client import RazorpayClient


def get_identity_client(request: Request) -> IdentityClient:
    return request.app.state.identity_client


def get_control_client(request: Request) -> ControlClient:
    return request.app.state.control_client


def get_delivery_client(request: Request) -> Optional[DeliveryClient]:
    return getattr(request.app.state, "delivery_client", None)


def get_razorpay_client(request: Request) -> Optional[RazorpayClient]:
    return getattr(request.app.state, "razorpay_client", None)


async def get_actor(
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    authorization: Optional[str] = Header(None),
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
) -> Actor:
    """
    Who is calling and which organization they act in, as decided by identity. A client
    admin may target any organization of their client via `X-Organization-Id`; everyone
    else acts in their own.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationRequiredError()
    return await identity.resolve_actor(authorization, x_organization_id)


CurrentActor = Annotated[Actor, Depends(get_actor)]



def require_idempotency_key(idempotency_key: Optional[str]) -> str:
    """Money-moving and document-issuing calls (payments, notes, issuing) must carry an Idempotency-Key."""
    if not idempotency_key:
        raise IdempotencyKeyRequiredError()
    return idempotency_key


def require_permission(permission: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold `permission`."""

    async def guard(actor: CurrentActor) -> Actor:
        if not actor.has(permission):
            raise PermissionDeniedError(permission)
        return actor

    guard.__name__ = f"require_{permission.replace('.', '_')}"
    return guard


def require_any_permission(*codes: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold at least one of `codes` (the first is named when refused)."""

    async def guard(actor: CurrentActor) -> Actor:
        if not any(actor.has(code) for code in codes):
            raise PermissionDeniedError(codes[0])
        return actor

    guard.__name__ = "require_any_" + "_or_".join(code.replace(".", "_") for code in codes)
    return guard


def verify_internal_caller(
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
) -> None:
    """Guard for /internal/* endpoints: only other FBOS services may call them."""
    expected = settings.internal_service_token
    if not expected:
        if settings.app_env == "development":
            return
        raise PermissionDeniedError("internal")
    if not x_fbos_internal_token or not secrets.compare_digest(x_fbos_internal_token, expected):
        raise PermissionDeniedError("internal")


async def get_organization_id(actor: CurrentActor) -> uuid.UUID:
    return actor.organization_id


async def get_current_user_id(actor: CurrentActor) -> uuid.UUID:
    return actor.user_id


DatabaseSession = Annotated[AsyncSession, Depends(get_db)]
OrgId = Annotated[uuid.UUID, Depends(get_organization_id)]
UserId = Annotated[uuid.UUID, Depends(get_current_user_id)]

__all__ = [
    "DatabaseSession",
    "CurrentActor",
    "OrgId",
    "UserId",
    "get_db",
    "get_actor",
    "require_permission",
    "verify_internal_caller",
]
