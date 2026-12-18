import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CLIENT_ADMIN, CurrentActor, DatabaseSession, OrgId, SubjectCleanup, require_permission
from schemas.client import ClientCreate, ClientMatch, ClientResponse, ClientUpdate, ContactCreate, ContactResponse
from schemas.common import PageResponse
from schemas.deletion import DeletionImpact
from services import client_matches, notifications
from services.client_deletion import client_deletion_impact, delete_client as remove_client
from services.client_service import ClientService

router = APIRouter(prefix="/clients", tags=["clients"])

CAN_READ = Depends(require_permission("revenue.client.read"))
CAN_WRITE = Depends(require_permission("revenue.client.write"))


@router.get("", response_model=PageResponse[ClientResponse], dependencies=[CAN_READ])
async def list_clients(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="Filter by status: prospect, active, inactive"),
    key_account: Optional[bool] = Query(None, description="Filter by key account flag"),
    market_segment_id: Optional[str] = Query(None, description="Filter by market segment id, or 'none'"),
    q: Optional[str] = Query(
        None,
        max_length=100,
        description="Code, name, legal name, GSTIN, or a contact's name, email or phone contains (2 characters or more)",
    ),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[ClientResponse]:
    """List customers with keyset cursor pagination."""
    return await ClientService.list_clients(
        session=session,
        org_id=org_id,
        status=status,
        key_account=key_account,
        market_segment_id=market_segment_id,
        q=q,
        limit=limit,
        cursor=cursor,
        page=page,
    )


@router.get("/matches", response_model=list[ClientMatch], dependencies=[CAN_READ])
async def find_client_matches(
    session: DatabaseSession,
    org_id: OrgId,
    gstin: Optional[str] = Query(None, max_length=20),
    pan: Optional[str] = Query(None, max_length=20),
    email: Optional[str] = Query(None, max_length=255, description="A contact's email"),
    name: Optional[str] = Query(None, max_length=255),
) -> list[ClientMatch]:
    """Customers that may be the same business (e.g. before converting a lead), strongest match first."""
    return await client_matches.find_matches(session, org_id, gstin=gstin, pan=pan, email=email, name=name)


@router.post("", response_model=ClientResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_client(
    payload: ClientCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ClientResponse:
    """Create a new customer with GSTIN verification."""
    client = await ClientService.create_client(session=session, org_id=org_id, payload=payload)
    await session.commit()
    notifications.customer_assigned(actor, client)
    response.headers["ETag"] = f'"{client.version}"'
    return client


@router.get("/{client_id}", response_model=ClientResponse, dependencies=[CAN_READ])
async def get_client(
    client_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> ClientResponse:
    """Retrieve customer details by id."""
    client = await ClientService.get_client(session=session, client_id=client_id, org_id=org_id)
    response.headers["ETag"] = f'"{client.version}"'
    return client


@router.patch("/{client_id}", response_model=ClientResponse, dependencies=[CAN_WRITE])
async def update_client(
    client_id: uuid.UUID,
    payload: ClientUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ClientResponse:
    """Update customer fields with optimistic concurrency control."""
    client = await ClientService.update_client(
        session=session,
        client_id=client_id,
        org_id=org_id,
        payload=payload,
        if_match=if_match,
        actor=actor,
    )
    await session.commit()
    if payload.owner_user_id is not None:
        notifications.customer_assigned(actor, client)
    response.headers["ETag"] = f'"{client.version}"'
    return client


@router.post(
    "/{client_id}/contacts", response_model=ContactResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_client_contact(
    client_id: uuid.UUID,
    payload: ContactCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ContactResponse:
    """Add a new contact person to the specified customer."""
    contact = await ClientService.add_contact(
        session=session,
        client_id=client_id,
        org_id=org_id,
        payload=payload,
    )
    await session.commit()
    return contact


@router.get("/{client_id}/deletion-impact", response_model=DeletionImpact, dependencies=[CLIENT_ADMIN])
async def get_client_deletion_impact(
    client_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    cleanup: SubjectCleanup,
) -> DeletionImpact:
    """Preview blockers and records that will be deleted or unlinked if this customer is deleted."""
    return await client_deletion_impact(session, org_id, client_id, cleanup)


@router.delete("/{client_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CLIENT_ADMIN])
async def delete_client(
    client_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    cleanup: SubjectCleanup,
) -> Response:
    """Permanently delete a customer with no financial/signed-contract history and cascade cleanup."""
    await remove_client(session, actor, client_id, cleanup)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
