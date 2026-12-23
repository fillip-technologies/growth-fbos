import secrets
import uuid
from typing import Annotated, Awaitable, Callable, Optional

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.session import get_db_session
from exceptions import AuthenticationRequiredError, ClientAdminRequiredError, PermissionDeniedError
from permissions import PROJECT_PROFIT_READ
from schemas.price_visibility import price_visible
from services.identity_client import Actor, IdentityClient
from services.names import UserNamer
from services.people_cost_client import PeopleCostClient
from services.people_hr_client import PeopleHrClient
from services.revenue_client import RevenueClient
from services.subject_cleanup_client import SubjectCleanupClient


def get_identity_client(request: Request) -> IdentityClient:
    return request.app.state.identity_client


def get_revenue_client(request: Request) -> Optional[RevenueClient]:
    return getattr(request.app.state, "revenue_client", None)


def get_people_hr_client(request: Request) -> Optional[PeopleHrClient]:
    return getattr(request.app.state, "people_hr_client", None)


def get_people_cost_client(request: Request) -> Optional[PeopleCostClient]:
    return getattr(request.app.state, "people_cost_client", None)


def get_subject_cleanup_client(request: Request) -> SubjectCleanupClient:
    return request.app.state.subject_cleanup_client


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


def require_permission(permission: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold `permission`."""

    async def guard(actor: CurrentActor) -> Actor:
        if not actor.has(permission):
            raise PermissionDeniedError(permission)
        return actor

    guard.__name__ = f"require_{permission.replace('.', '_')}"
    return guard


def require_any_permission(*permissions: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold at least one of `permissions` (the first is named when refused)."""

    async def guard(actor: CurrentActor) -> Actor:
        if not any(actor.has(permission) for permission in permissions):
            raise PermissionDeniedError(permissions[0])
        return actor

    guard.__name__ = "require_any_of_" + "_or_".join(p.replace(".", "_") for p in permissions)
    return guard


async def show_agreed_price(actor: CurrentActor) -> None:
    """Route dependency: this request's project responses carry the agreed price only for those who may see it."""
    price_visible.set(actor.has(PROJECT_PROFIT_READ))


SHOW_PRICE = Depends(show_agreed_price)


async def require_client_admin(actor: CurrentActor) -> Actor:
    """Route guard: only a client admin (identity's superuser) may do this."""
    if not actor.is_superuser:
        raise ClientAdminRequiredError()
    return actor


CLIENT_ADMIN = Depends(require_client_admin)


async def get_organization_id(actor: CurrentActor) -> uuid.UUID:
    return actor.organization_id


async def get_current_user_id(actor: CurrentActor) -> uuid.UUID:
    return actor.user_id


DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
# Who belongs to which team, asked of identity (services/assignees.py).
People = Annotated[IdentityClient, Depends(get_identity_client)]
PeopleHr = Annotated[Optional[PeopleHrClient], Depends(get_people_hr_client)]
Revenue = Annotated[Optional[RevenueClient], Depends(get_revenue_client)]
PeopleCost = Annotated[Optional[PeopleCostClient], Depends(get_people_cost_client)]
SubjectCleanup = Annotated[SubjectCleanupClient, Depends(get_subject_cleanup_client)]
OrgId = Annotated[uuid.UUID, Depends(get_organization_id)]
UserId = Annotated[uuid.UUID, Depends(get_current_user_id)]


async def get_user_namer(identity: People, org_id: OrgId) -> UserNamer:
    return UserNamer(identity, org_id)


# Names the people on a route's result before it goes out (services/names.py): `return await names(result)`.
NameUsers = Annotated[UserNamer, Depends(get_user_namer)]


def verify_internal_caller(x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token")) -> None:
    """Guard for /internal/* endpoints: only other FBOS services may call them."""
    expected = settings.internal_service_token
    if not expected:
        if settings.app_env == "development":
            return
        raise PermissionDeniedError("internal")
    if not x_fbos_internal_token or not secrets.compare_digest(x_fbos_internal_token, expected):
        raise PermissionDeniedError("internal")


__all__ = [
    "get_db_session",
    "DatabaseSession",
    "CurrentActor",
    "OrgId",
    "UserId",
    "get_actor",
    "get_identity_client",
    "get_organization_id",
    "get_current_user_id",
    "require_permission",
    "require_any_permission",
    "require_client_admin",
    "CLIENT_ADMIN",
    "SHOW_PRICE",
    "show_agreed_price",
    "get_subject_cleanup_client",
    "SubjectCleanup",
    "verify_internal_caller",
    "People",
    "NameUsers",
]
