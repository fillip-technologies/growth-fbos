from typing import Optional
import uuid

from fastapi import APIRouter, Body, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, Delivery, Revenue, require_permission
import permissions
from schemas.common import PageResponse
from schemas.vault import (
    SecretKind,
    SecretScope,
    VaultAccessEventResponse,
    VaultGrantCreate,
    VaultGrantResponse,
    VaultRevealRequest,
    VaultRevealResponse,
    VaultSecretCreate,
    VaultSecretResponse,
    VaultSecretUpdate,
    VaultVersionResponse,
)
import services.vault_service as service

router = APIRouter(prefix="/vault", tags=["vault"])

CAN_READ = Depends(require_permission(permissions.VAULT_READ))
CAN_WRITE = Depends(require_permission(permissions.VAULT_WRITE))


@router.get("/secrets", response_model=PageResponse[VaultSecretResponse], dependencies=[CAN_READ])
async def list_secrets(
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    revenue: Revenue,
    scope: Optional[SecretScope] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    work_unit_id: Optional[uuid.UUID] = Query(None),
    kind: Optional[SecretKind] = Query(None),
    q: Optional[str] = Query(None),
    include_archived: bool = Query(False),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[VaultSecretResponse]:
    """List secrets visible to the caller, filtered in SQL before pagination."""
    return await service.list_secrets(
        session,
        actor,
        delivery,
        revenue,
        scope=scope,
        client_id=client_id,
        work_unit_id=work_unit_id,
        kind=kind,
        q=q,
        include_archived=include_archived,
        limit=limit,
        cursor=cursor,
        page=page,
    )


@router.post(
    "/secrets",
    response_model=VaultSecretResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_secret(
    payload: VaultSecretCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    revenue: Revenue,
) -> VaultSecretResponse:
    """Create an encrypted secret and grant manage access to the creator."""
    return await service.create_secret(session, actor, payload, delivery, revenue)


@router.get("/secrets/{secret_id}", response_model=VaultSecretResponse, dependencies=[CAN_READ])
async def get_secret(
    secret_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    revenue: Revenue,
) -> VaultSecretResponse:
    """Get secret metadata (never returns encrypted payload)."""
    return await service.get_secret(session, actor, secret_id, delivery, revenue)


@router.patch("/secrets/{secret_id}", response_model=VaultSecretResponse, dependencies=[CAN_WRITE])
async def update_secret(
    secret_id: uuid.UUID,
    payload: VaultSecretUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    revenue: Revenue,
) -> VaultSecretResponse:
    """Update secret metadata and/or store a new encrypted version."""
    return await service.update_secret(session, actor, secret_id, payload, delivery, revenue)


@router.delete(
    "/secrets/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
)
async def archive_secret(
    secret_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> None:
    """Archive a secret (requires manage access)."""
    await service.archive_secret(session, actor, secret_id, delivery)


@router.post(
    "/secrets/{secret_id}/reveals",
    response_model=VaultRevealResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_READ],
)
async def reveal_secret(
    secret_id: uuid.UUID,
    response: Response,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    payload: Optional[VaultRevealRequest] = Body(default=None),
) -> VaultRevealResponse:
    """Decrypt and reveal a secret value (ordinary grant reveal or logged break-glass)."""
    result = await service.reveal_secret(
        session, actor, secret_id, payload or VaultRevealRequest(), delivery
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(
    "/secrets/{secret_id}/versions",
    response_model=list[VaultVersionResponse],
    dependencies=[CAN_READ],
)
async def list_versions(
    secret_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> list[VaultVersionResponse]:
    """List version metadata for a secret (manage level or vault.manage)."""
    return await service.list_versions(session, actor, secret_id, delivery)


@router.get(
    "/secrets/{secret_id}/grants",
    response_model=list[VaultGrantResponse],
    dependencies=[CAN_READ],
)
async def list_grants(
    secret_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> list[VaultGrantResponse]:
    """List sharing grants for a secret (manage level or vault.manage)."""
    return await service.list_grants(session, actor, secret_id, delivery)


@router.post(
    "/secrets/{secret_id}/grants",
    response_model=VaultGrantResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_READ],
)
async def add_grant(
    secret_id: uuid.UUID,
    payload: VaultGrantCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> VaultGrantResponse:
    """Share a secret with a user, org unit, or its project team."""
    return await service.add_grant(session, actor, secret_id, payload, delivery)


@router.delete(
    "/secrets/{secret_id}/grants/{grant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_READ],
)
async def remove_grant(
    secret_id: uuid.UUID,
    grant_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> None:
    """Revoke a sharing grant (refuses to remove the last active manage grant)."""
    await service.remove_grant(session, actor, secret_id, grant_id, delivery)


@router.get(
    "/secrets/{secret_id}/access-events",
    response_model=PageResponse[VaultAccessEventResponse],
    dependencies=[CAN_READ],
)
async def list_access_events(
    secret_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[VaultAccessEventResponse]:
    """List access events for a secret, newest first."""
    return await service.list_access_events(
        session, actor, secret_id, delivery, limit=limit, cursor=cursor, page=page
    )
