import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, Revenue, require_permission
from permissions import SUPPORT_READ, SUPPORT_WRITE
from schemas.common import PageResponse
from schemas.support import (
    SupportSlaPolicyResponse,
    SupportSlaPolicySet,
    SupportSummaryResponse,
    SupportTicketCreate,
    SupportTicketResponse,
    SupportTicketUpdate,
    TicketAssign,
    TicketCommentCreate,
    TicketCommentResponse,
    TicketEscalate,
    TicketResolve,
    TicketSurvey,
    TicketVerify,
)
from services import support_service

router = APIRouter(tags=["support-desk"])

CAN_READ = Depends(require_permission(SUPPORT_READ))
CAN_WRITE = Depends(require_permission(SUPPORT_WRITE))


def _etag(response: Response, ticket: SupportTicketResponse) -> SupportTicketResponse:
    response.headers["ETag"] = f'"{ticket.version}"'
    return ticket


@router.get("/support-sla-policies", response_model=list[SupportSlaPolicyResponse], dependencies=[CAN_READ])
async def list_support_sla_policies(
    session: DatabaseSession,
    org_id: OrgId,
) -> list[SupportSlaPolicyResponse]:
    """Read per-priority support response & resolution SLA targets for the organization."""
    return await support_service.list_sla_policies(session, org_id)


@router.put("/support-sla-policies", response_model=list[SupportSlaPolicyResponse], dependencies=[CAN_WRITE])
async def replace_support_sla_policies(
    payload: SupportSlaPolicySet,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[SupportSlaPolicyResponse]:
    """Save priority SLA response & resolution hours and escalation contacts."""
    policies = await support_service.replace_sla_policies(session, org_id, payload)
    await session.commit()
    return policies


@router.get("/support-tickets/summary", response_model=SupportSummaryResponse, dependencies=[CAN_READ])
async def support_ticket_summary(session: DatabaseSession, org_id: OrgId) -> SupportSummaryResponse:
    """Open, breached, at-risk, escalated, linked Fixly visits, and average CSAT summary."""
    return await support_service.summary(session, org_id)


@router.get("/support-tickets", response_model=PageResponse[SupportTicketResponse], dependencies=[CAN_READ])
async def list_support_tickets(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    priority: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    amc_id: Optional[uuid.UUID] = Query(None),
    assignee_user_id: Optional[uuid.UUID] = Query(None),
    breached_only: bool = Query(False),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[SupportTicketResponse]:
    """List support tickets with priority, SLA status, and Fixly visit link."""
    return await support_service.list_tickets(
        session,
        org_id,
        status=status_,
        priority=priority,
        client_id=client_id,
        amc_id=amc_id,
        assignee_user_id=assignee_user_id,
        breached_only=breached_only,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/support-tickets", response_model=SupportTicketResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_support_ticket(
    payload: SupportTicketCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    revenue: Revenue,
    response: Response,
) -> SupportTicketResponse:
    """Open a support ticket and compute SLA response/resolution due timestamps."""
    ticket = await support_service.create_ticket(session, org_id, actor.user_id, payload, revenue=revenue)
    await session.commit()
    return _etag(response, ticket)


@router.get("/support-tickets/{ticket_id}", response_model=SupportTicketResponse, dependencies=[CAN_READ])
async def get_support_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Fetch ticket details, SLA status, and full conversation thread."""
    return _etag(response, await support_service.get_ticket_response(session, org_id, ticket_id))


@router.patch("/support-tickets/{ticket_id}", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def update_support_ticket(
    ticket_id: uuid.UUID,
    payload: SupportTicketUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    revenue: Revenue,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> SupportTicketResponse:
    """Update ticket priority, Fixly visit ID link, category, or working status (If-Match required)."""
    ticket = await support_service.update_ticket(session, org_id, ticket_id, payload, if_match, revenue=revenue)
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/assign", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def assign_support_ticket(
    ticket_id: uuid.UUID,
    payload: TicketAssign,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Assign ticket to an agent/unit and record first response timestamp."""
    ticket = await support_service.assign_ticket(session, org_id, ticket_id, payload)
    await session.commit()
    return _etag(response, ticket)


@router.post(
    "/support-tickets/{ticket_id}/comments",
    response_model=TicketCommentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_support_ticket_comment(
    ticket_id: uuid.UUID,
    payload: TicketCommentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> TicketCommentResponse:
    """Post a customer-visible reply or internal agent note."""
    comment = await support_service.add_comment(session, org_id, actor.user_id, actor.name, ticket_id, payload)
    await session.commit()
    return comment


@router.post("/support-tickets/{ticket_id}/escalate", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def escalate_support_ticket(
    ticket_id: uuid.UUID,
    payload: TicketEscalate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> SupportTicketResponse:
    """Escalate an open ticket to a higher tier / escalation owner."""
    ticket = await support_service.escalate_ticket(session, org_id, actor.user_id, actor.name, ticket_id, payload)
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/resolve", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def resolve_support_ticket(
    ticket_id: uuid.UUID,
    payload: TicketResolve,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    revenue: Revenue,
    response: Response,
) -> SupportTicketResponse:
    """Mark a support ticket as resolved."""
    ticket = await support_service.resolve_ticket(
        session, org_id, actor.user_id, actor.name, ticket_id, payload, revenue=revenue
    )
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/verify", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def verify_support_ticket(
    ticket_id: uuid.UUID,
    payload: TicketVerify,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Record customer verification of the resolution and optional CSAT score."""
    ticket = await support_service.verify_ticket(session, org_id, ticket_id, payload)
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/survey", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def submit_support_survey(
    ticket_id: uuid.UUID,
    payload: TicketSurvey,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Record or update CSAT rating (1-5) after resolution."""
    ticket = await support_service.record_survey(session, org_id, ticket_id, payload)
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/close", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def close_support_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Close a resolved or verified support ticket."""
    ticket = await support_service.close_ticket(session, org_id, ticket_id)
    await session.commit()
    return _etag(response, ticket)


@router.post("/support-tickets/{ticket_id}/reopen", response_model=SupportTicketResponse, dependencies=[CAN_WRITE])
async def reopen_support_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SupportTicketResponse:
    """Reopen a resolved or closed support ticket."""
    ticket = await support_service.reopen_ticket(session, org_id, ticket_id)
    await session.commit()
    return _etag(response, ticket)
