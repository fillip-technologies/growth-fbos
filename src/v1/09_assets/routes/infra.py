import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
import services.infra_service as service
from dependencies import DatabaseSession, OrgId, UserId, require_any_permission, require_permission
from schemas.common import PageResponse
from schemas.infra import (
    InfraExpiryAlertResponse,
    InfraResourceCreate,
    InfraResourceRenew,
    InfraResourceResponse,
    InfraResourceUpdate,
    InfraSummaryResponse,
    ItTicketAssign,
    ItTicketCreate,
    ItTicketResolve,
    ItTicketResponse,
    ItTicketUpdate,
)

router = APIRouter(tags=["it-infra"])

CAN_READ = Depends(require_permission(permissions.INFRA_READ))
CAN_REQUEST = Depends(require_any_permission(permissions.INFRA_REQUEST, permissions.INFRA_WRITE))
CAN_WRITE = Depends(require_permission(permissions.INFRA_WRITE))


@router.get("/infra/summary", response_model=InfraSummaryResponse, dependencies=[CAN_READ])
async def get_infra_summary(session: DatabaseSession, org_id: OrgId) -> InfraSummaryResponse:
    return await service.get_infra_summary(session, org_id)


@router.get("/infra/alerts", response_model=list[InfraExpiryAlertResponse], dependencies=[CAN_READ])
async def list_expiry_alerts(
    session: DatabaseSession,
    org_id: OrgId,
    within_days: int = Query(30, ge=0, le=365),
) -> list[InfraExpiryAlertResponse]:
    return await service.list_expiry_alerts(session, org_id, within_days=within_days)


@router.get("/infra/resources", response_model=PageResponse[InfraResourceResponse], dependencies=[CAN_READ])
async def list_resources(
    session: DatabaseSession,
    org_id: OrgId,
    resource_type: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    environment: Optional[str] = Query(None),
    expiring_within_days: Optional[int] = Query(None, ge=0, le=365),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[InfraResourceResponse]:
    return await service.list_resources(
        session,
        org_id,
        resource_type=resource_type,
        status_filter=status_,
        environment=environment,
        expiring_within_days=expiring_within_days,
        q=q,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "/infra/resources",
    response_model=InfraResourceResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_resource(
    payload: InfraResourceCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> InfraResourceResponse:
    row = await service.create_resource(session, org_id, payload)
    await session.commit()
    return row


@router.get("/infra/resources/{resource_id}", response_model=InfraResourceResponse, dependencies=[CAN_READ])
async def get_resource(
    resource_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> InfraResourceResponse:
    return await service.get_resource(session, org_id, resource_id)


@router.patch("/infra/resources/{resource_id}", response_model=InfraResourceResponse, dependencies=[CAN_WRITE])
async def update_resource(
    resource_id: uuid.UUID,
    payload: InfraResourceUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> InfraResourceResponse:
    row = await service.update_resource(session, org_id, resource_id, payload)
    await session.commit()
    return row


@router.post(
    "/infra/resources/{resource_id}/renew",
    response_model=InfraResourceResponse,
    dependencies=[CAN_WRITE],
)
async def renew_resource(
    resource_id: uuid.UUID,
    payload: InfraResourceRenew,
    session: DatabaseSession,
    org_id: OrgId,
) -> InfraResourceResponse:
    row = await service.renew_resource(session, org_id, resource_id, payload)
    await session.commit()
    return row


# --- IT Helpdesk Tickets -----------------------------------------------------


@router.get("/it-tickets", response_model=PageResponse[ItTicketResponse], dependencies=[CAN_READ])
async def list_tickets(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    priority: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    requester_user_id: Optional[uuid.UUID] = Query(None),
    assignee_user_id: Optional[uuid.UUID] = Query(None),
    asset_id: Optional[uuid.UUID] = Query(None),
    infra_resource_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ItTicketResponse]:
    return await service.list_tickets(
        session,
        org_id,
        status_filter=status_,
        priority=priority,
        category=category,
        requester_user_id=requester_user_id,
        assignee_user_id=assignee_user_id,
        asset_id=asset_id,
        infra_resource_id=infra_resource_id,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "/it-tickets",
    response_model=ItTicketResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_REQUEST],
)
async def create_ticket(
    payload: ItTicketCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> ItTicketResponse:
    row = await service.create_ticket(session, org_id, user_id, payload)
    await session.commit()
    return row


@router.get("/it-tickets/{ticket_id}", response_model=ItTicketResponse, dependencies=[CAN_READ])
async def get_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> ItTicketResponse:
    return await service.get_ticket(session, org_id, ticket_id)


@router.patch("/it-tickets/{ticket_id}", response_model=ItTicketResponse, dependencies=[CAN_WRITE])
async def update_ticket(
    ticket_id: uuid.UUID,
    payload: ItTicketUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> ItTicketResponse:
    row = await service.update_ticket(session, org_id, ticket_id, payload)
    await session.commit()
    return row


@router.post("/it-tickets/{ticket_id}/assign", response_model=ItTicketResponse, dependencies=[CAN_WRITE])
async def assign_ticket(
    ticket_id: uuid.UUID,
    payload: ItTicketAssign,
    session: DatabaseSession,
    org_id: OrgId,
) -> ItTicketResponse:
    row = await service.assign_ticket(session, org_id, ticket_id, payload)
    await session.commit()
    return row


@router.post("/it-tickets/{ticket_id}/resolve", response_model=ItTicketResponse, dependencies=[CAN_WRITE])
async def resolve_ticket(
    ticket_id: uuid.UUID,
    payload: ItTicketResolve,
    session: DatabaseSession,
    org_id: OrgId,
) -> ItTicketResponse:
    row = await service.resolve_ticket(session, org_id, ticket_id, payload)
    await session.commit()
    return row


@router.post("/it-tickets/{ticket_id}/close", response_model=ItTicketResponse, dependencies=[CAN_WRITE])
async def close_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> ItTicketResponse:
    row = await service.close_ticket(session, org_id, ticket_id)
    await session.commit()
    return row
