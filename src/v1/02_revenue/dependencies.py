import secrets
import uuid
from typing import Annotated, Awaitable, Callable, Optional
from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.session import async_session_factory, get_db_session
from exceptions import (
    ApolloNotConfiguredError,
    AuthenticationRequiredError,
    ClientAdminRequiredError,
    IdempotencyKeyRequiredError,
    PermissionDeniedError,
    ProspectingNotAvailableError,
)
from services.apollo_client import ApolloClient
from services.company_sources import CompanyConnectors
from services.delivery_client import DeliveryClient
from services.documents_client import DocumentsClient
from services.control_client import ControlClient
from services.identity_client import Actor, IdentityClient
from services.subject_cleanup_client import SubjectCleanupClient
from services.website_reader import WebsiteReader


def get_identity_client(request: Request) -> IdentityClient:
    return request.app.state.identity_client


def get_documents_client(request: Request) -> DocumentsClient:
    return request.app.state.documents_client


def get_delivery_client(request: Request) -> DeliveryClient:
    return request.app.state.delivery_client


def get_control_client(request: Request) -> ControlClient:
    return request.app.state.control_client


def get_subject_cleanup_client(request: Request) -> SubjectCleanupClient:
    return request.app.state.subject_cleanup_client


def get_apollo_client(request: Request) -> ApolloClient:
    """Apollo's client, only when this server has a key: Apollo routes answer 503 without one."""
    client: ApolloClient = request.app.state.apollo_client
    if not client.configured:
        raise ApolloNotConfiguredError()
    return client


def get_company_connectors(request: Request) -> CompanyConnectors:
    return request.app.state.company_connectors


def get_website_reader(request: Request) -> WebsiteReader:
    return request.app.state.website_reader


def get_run_session_factory():
    """Opens the sessions a run started by a person uses in the background, after the request has ended."""
    return async_session_factory


def get_authorization(authorization: Optional[str] = Header(None)) -> str:
    """The caller's bearer token, forwarded as is when revenue calls another service for them."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationRequiredError()
    return authorization


async def get_actor(
    authorization: Annotated[str, Depends(get_authorization)],
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
) -> Actor:
    """
    Who is calling and which organization they act in, as decided by identity. A client
    admin may target any organization of their client via `X-Organization-Id`; everyone
    else acts in their own.
    """
    return await identity.resolve_actor(authorization, x_organization_id)


CurrentActor = Annotated[Actor, Depends(get_actor)]
Authorization = Annotated[str, Depends(get_authorization)]
Documents = Annotated[DocumentsClient, Depends(get_documents_client)]
Apollo = Annotated[ApolloClient, Depends(get_apollo_client)]
Delivery = Annotated[DeliveryClient, Depends(get_delivery_client)]
Connectors = Annotated[CompanyConnectors, Depends(get_company_connectors)]
SiteReader = Annotated[WebsiteReader, Depends(get_website_reader)]
Identity = Annotated[IdentityClient, Depends(get_identity_client)]
SubjectCleanup = Annotated[SubjectCleanupClient, Depends(get_subject_cleanup_client)]


def verify_internal_caller(x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token")) -> None:
    """Guard for /internal/* endpoints: only other FBOS services may call them."""
    expected = settings.internal_service_token
    if not expected:
        if settings.app_env == "development":
            return
        raise PermissionDeniedError("internal")
    if not x_fbos_internal_token or not secrets.compare_digest(x_fbos_internal_token, expected):
        raise PermissionDeniedError("internal")


def require_permission(permission: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold `permission`."""

    async def guard(actor: CurrentActor) -> Actor:
        if not actor.has(permission):
            raise PermissionDeniedError(permission)
        return actor

    guard.__name__ = f"require_{permission.replace('.', '_')}"
    return guard


def require_any_permission(*permission_codes: str) -> Callable[..., Awaitable[Actor]]:
    """Route guard: the actor must hold at least one of the named permissions."""

    async def guard(actor: CurrentActor) -> Actor:
        if any(actor.has(code) for code in permission_codes):
            return actor
        raise PermissionDeniedError(permission_codes[0])

    guard.__name__ = "require_any_of_" + "_or_".join(code.replace(".", "_") for code in permission_codes)
    return guard


async def require_client_admin(actor: CurrentActor) -> Actor:
    """Route guard: only a client admin (identity's superuser) may do this."""
    if not actor.is_superuser:
        raise ClientAdminRequiredError()
    return actor


CLIENT_ADMIN = Depends(require_client_admin)


async def require_prospecting_organization(actor: CurrentActor) -> Actor:
    """
    Route guard for everything prospecting: Apollo's terms allow the key owner's own company only,
    so any other organization, or every one while PROSPECTING_ORGANIZATION_ID is unset, gets
    403 PROSPECTING_NOT_AVAILABLE. Listed before the permission guard, so it answers first.
    """
    allowed = settings.prospecting_organization_id
    if allowed is None or actor.organization_id != allowed:
        raise ProspectingNotAvailableError()
    return actor


PROSPECTING_ONLY = Depends(require_prospecting_organization)


async def require_signed_in(actor: CurrentActor) -> Actor:
    """Route guard for what any signed-in person may ask, whatever their permissions."""
    return actor


async def get_organization_id(actor: CurrentActor) -> uuid.UUID:
    return actor.organization_id


async def get_current_user_id(actor: CurrentActor) -> uuid.UUID:
    return actor.user_id


DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
OrgId = Annotated[uuid.UUID, Depends(get_organization_id)]
UserId = Annotated[uuid.UUID, Depends(get_current_user_id)]


def require_idempotency_key(idempotency_key: Optional[str]) -> str:
    """Enforce the spec's 'Idempotency-Key required' rule for endpoints that
    create money-moving or document-issuing side effects (payments, credit
    notes, invoice issue). Raises 400 IDEMPOTENCY_KEY_REQUIRED when absent.
    """
    if not idempotency_key:
        raise IdempotencyKeyRequiredError()
    return idempotency_key


__all__ = [
    "get_db_session",
    "DatabaseSession",
    "CurrentActor",
    "Authorization",
    "Documents",
    "Delivery",
    "Identity",
    "verify_internal_caller",
    "OrgId",
    "UserId",
    "get_actor",
    "get_identity_client",
    "get_apollo_client",
    "Apollo",
    "Connectors",
    "SiteReader",
    "get_company_connectors",
    "get_website_reader",
    "get_run_session_factory",
    "PROSPECTING_ONLY",
    "require_signed_in",
    "require_prospecting_organization",
    "get_organization_id",
    "get_current_user_id",
    "require_permission",
    "require_any_permission",
    "require_client_admin",
    "CLIENT_ADMIN",
    "get_subject_cleanup_client",
    "SubjectCleanup",
    "require_idempotency_key",
]
