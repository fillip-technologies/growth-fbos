import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel

from dependencies import (
    CLIENT_ADMIN,
    Apollo,
    Authorization,
    CurrentActor,
    DatabaseSession,
    Delivery,
    Identity,
    OrgId,
    SubjectCleanup,
    require_permission,
)
from exceptions import PermissionDeniedError
from permissions import CLIENT_WRITE, LEAD_READ, LEAD_WRITE, PROSPECT_REVEAL_MOBILE, PROSPECT_SPEND_CREDITS
from schemas.activity import ActivityResponse
from schemas.common import PageResponse
from schemas.deletion import DeletionImpact
from schemas.lead_enrichment import (
    LeadEnrichmentPreviewRequest,
    LeadEnrichmentPreviewResult,
    LeadEnrichmentResponse,
    LeadEnrichRequest,
    LeadEnrichResult,
)
from schemas.prospect import FindContactResult
from schemas.lead import (
    LeadBulkAssign,
    LeadBulkAssignResult,
    LeadCallCreate,
    LeadCallTaskRef,
    LeadCreate,
    LeadDisqualify,
    LeadEventResponse,
    LeadPerson,
    LeadQualifyRequest,
    LeadQualifyResult,
    LeadResponse,
    LeadTransfer,
    LeadUpdate,
)
from services import lead_enrichment, notifications, prospect_contact
from services.activity_tasks import DeliveryCaller
from services.lead_deletion import delete_lead as remove_lead, lead_deletion_impact
from services.lead_service import LeadService
from services.website_leads_client import website_leads_client

router = APIRouter(prefix="/leads", tags=["leads"])

CAN_READ = Depends(require_permission(LEAD_READ))
CAN_WRITE = Depends(require_permission(LEAD_WRITE))
CAN_SPEND_CREDITS = Depends(require_permission(PROSPECT_SPEND_CREDITS))
CAN_REVEAL_MOBILE = Depends(require_permission(PROSPECT_REVEAL_MOBILE))


async def _require_mobile_permission_if_requested(payload: LeadEnrichRequest, actor: CurrentActor) -> None:
    if payload.mobile and not actor.has(PROSPECT_REVEAL_MOBILE):
        raise PermissionDeniedError(PROSPECT_REVEAL_MOBILE)


class LeadCallResponse(BaseModel):
    """The lead after the call (contacted after its first one) and the call on its timeline."""

    lead: LeadResponse
    activity: ActivityResponse
    # The delivery task the call finished or was recorded as, and the follow-up task it added.
    task: Optional[LeadCallTaskRef] = None
    follow_up_task: Optional[LeadCallTaskRef] = None


def _etag(response: Response, lead: LeadResponse) -> None:
    response.headers["ETag"] = f'"{lead.version}"'


@router.get(
    "", response_model=PageResponse[LeadResponse],
    dependencies=[CAN_READ],
)
async def list_leads(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="Filter by status: new, contacted, qualified, converted, disqualified"),
    vertical_id: Optional[uuid.UUID] = Query(None, description="Filter by vertical id"),
    owner_user_id: Optional[uuid.UUID] = Query(None, description="Only leads this person handles (sales outreach by)"),
    unclaimed: bool = Query(False, description="Only open leads nobody has claimed yet"),
    follow_up_due: Optional[date] = Query(None, description="Only open leads with a follow-up on or before this date"),
    source: Optional[str] = Query(None, description="Filter by lead source"),
    campaign_id: Optional[uuid.UUID] = Query(None, description="Filter by marketing campaign id"),
    market_segment_id: Optional[str] = Query(None, description="Filter by market segment id, or 'none'"),
    q: Optional[str] = Query(None, description="Lead code, contact name, email, phone or company contains (2 characters or more)"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[LeadResponse]:
    """
    List leads, newest first, with filtering. Pages by cursor, or by number with `page` (then
    `page.total` says how many leads match and `cursor` is ignored).
    """
    return await LeadService.list_leads(
        session=session,
        org_id=org_id,
        status=status,
        vertical_id=vertical_id,
        owner_user_id=owner_user_id,
        source=source,
        campaign_id=campaign_id,
        market_segment_id=market_segment_id,
        limit=limit,
        cursor=cursor,
        unclaimed=unclaimed,
        follow_up_due=follow_up_due,
        q=q,
        page=page,
    )


@router.get(
    "/assignable-people", response_model=list[LeadPerson],
    dependencies=[CAN_READ],
)
async def list_assignable_people(org_id: OrgId, identity: Identity) -> list[LeadPerson]:
    """
    Who may take leads: the organization's active people allowed to work them. Pages name the
    person handling a lead with it, and offer it when a lead is passed on.
    """
    people = await identity.people(org_id, LEAD_WRITE)
    return [LeadPerson(id=p.id, name=p.name) for p in people]


@router.post(
    "/assignments", response_model=LeadBulkAssignResult,
    dependencies=[CAN_WRITE],
)
async def assign_leads(
    payload: LeadBulkAssign,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Identity,
) -> LeadBulkAssignResult:
    """
    Give up to 100 unclaimed open leads to one person who may take leads (needs
    `revenue.lead.assign`). All or nothing: if any can't be assigned, 409 LEADS_NOT_ASSIGNABLE
    names them in `meta.leads` and nothing changes.
    """
    assigned = await LeadService.assign_leads(session, org_id, payload, actor, identity)
    await session.commit()
    notifications.leads_assigned(actor, assigned)
    return LeadBulkAssignResult(assigned=assigned)


@router.post(
    "/enrichment-preview", response_model=LeadEnrichmentPreviewResult,
    dependencies=[CAN_SPEND_CREDITS, CAN_WRITE],
)
async def preview_lead_enrichment(
    payload: LeadEnrichmentPreviewRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> LeadEnrichmentPreviewResult:
    """
    Preview which leads can be enriched through Apollo, why each skipped lead cannot, and the
    maximum credits it can cost. Never calls Apollo.
    """
    if payload.mobile and not actor.has(PROSPECT_REVEAL_MOBILE):
        raise PermissionDeniedError(PROSPECT_REVEAL_MOBILE)
    return await lead_enrichment.preview_enrichment(session, org_id, actor, payload)


@router.post(
    "", response_model=LeadResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_lead(
    payload: LeadCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Identity,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> LeadResponse:
    """
    Create a new lead with compliance consent evidence. It waits unclaimed unless someone is
    named to handle it: the person adding it, or (for sales managers) anyone who may take leads.
    """
    lead = await LeadService.create_lead(session=session, org_id=org_id, payload=payload, actor=actor, identity=identity)
    await session.commit()
    if lead.owner and lead.owner.id != actor.user_id:
        notifications.lead_assigned(actor, lead)
    _etag(response, lead)
    return lead


@router.get(
    "/{lead_id}", response_model=LeadResponse,
    dependencies=[CAN_READ],
)
async def get_lead(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> LeadResponse:
    """Retrieve details for a specific lead."""
    lead = await LeadService.get_lead(session=session, lead_id=lead_id, org_id=org_id)
    _etag(response, lead)
    return lead


@router.get(
    "/{lead_id}/events", response_model=list[LeadEventResponse],
    dependencies=[CAN_READ],
)
async def list_lead_events(lead_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> list[LeadEventResponse]:
    """The lead's history, oldest first: added, claimed, passed on (by whom, to whom, why), status changes."""
    return await LeadService.list_events(session, org_id, lead_id)


@router.patch(
    "/{lead_id}", response_model=LeadResponse,
    dependencies=[CAN_WRITE],
)
async def update_lead(
    lead_id: uuid.UUID,
    payload: LeadUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> LeadResponse:
    """
    Update the lead's score and details. A claimed lead's are changed by whoever handles it or a
    sales manager. Status and who handles it have their own actions. The contact, company,
    business line and source are corrected until the lead is qualified (then 409
    LEAD_DETAILS_FROZEN); each correction is a `details_changed` event with old and new values.
    """
    lead = await LeadService.update_lead(
        session=session, lead_id=lead_id, org_id=org_id, payload=payload, if_match=if_match, actor=actor
    )
    await session.commit()
    _etag(response, lead)
    return lead


@router.post(
    "/{lead_id}/claim", response_model=LeadResponse,
    dependencies=[CAN_WRITE],
)
async def claim_lead(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> LeadResponse:
    """Take an unclaimed lead: you become its sales outreach person. The first to claim it wins."""
    lead = await LeadService.claim_lead(session, org_id, lead_id, actor)
    await session.commit()
    _etag(response, lead)
    return lead


@router.post(
    "/{lead_id}/transfer", response_model=LeadResponse,
    dependencies=[CAN_WRITE],
)
async def transfer_lead(
    lead_id: uuid.UUID,
    payload: LeadTransfer,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Identity,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> LeadResponse:
    """
    Pass the lead to someone else who may take leads, or back to the unclaimed leads, with a
    reason. The person handling it may; anyone else needs `revenue.lead.assign`.
    """
    lead = await LeadService.transfer_lead(session, org_id, lead_id, payload, actor, identity, if_match)
    await session.commit()
    if lead.owner and lead.owner.id != actor.user_id:
        notifications.lead_assigned(actor, lead)
    _etag(response, lead)
    return lead


@router.post(
    "/{lead_id}/calls", response_model=LeadCallResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def log_lead_call(
    lead_id: uuid.UUID,
    payload: LeadCallCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    authorization: Authorization,
    delivery: Delivery,
    response: Response,
) -> LeadCallResponse:
    """
    Log a call with the lead: what was discussed (required), requirements, expectations, next
    action and follow-up date. The first call moves a new lead to contacted. `task` says what
    happens in tasks: the call is recorded as a done task of yours (the default), completes one
    of your open tasks about the lead, or keeps none; a follow-up date adds a follow-up task.
    """
    result = await LeadService.log_call(
        session, org_id, lead_id, payload, actor, DeliveryCaller(delivery, authorization)
    )
    await session.commit()
    if result.lead.status == "contacted":
        website_leads_client.push_status(org_id, result.lead)
    _etag(response, result.lead)
    return LeadCallResponse(
        lead=result.lead, activity=result.activity, task=result.task, follow_up_task=result.follow_up_task
    )


@router.post(
    "/{lead_id}/qualify", response_model=LeadQualifyResult,
    dependencies=[CAN_WRITE],
)
async def qualify_lead(
    lead_id: uuid.UUID,
    payload: LeadQualifyRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> LeadQualifyResult:
    """
    Qualify a contacted lead: its customer (existing, or a new prospect that becomes active when
    it accepts a quotation) and an opportunity. The lead is converted when a quotation is accepted.
    """
    if payload.new_client and not actor.has(CLIENT_WRITE):
        raise PermissionDeniedError(CLIENT_WRITE)
    result = await LeadService.qualify_lead(session, org_id, lead_id, payload, actor, if_match)
    await session.commit()
    website_leads_client.push_status(org_id, result.lead)
    return result


@router.post(
    "/{lead_id}/disqualify", response_model=LeadResponse,
    dependencies=[CAN_WRITE],
)
async def disqualify_lead(
    lead_id: uuid.UUID,
    payload: LeadDisqualify,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> LeadResponse:
    """Disqualify the lead with a reason; a qualified lead's open opportunity is marked lost with it."""
    lead = await LeadService.disqualify_lead(
        session=session, lead_id=lead_id, org_id=org_id, payload=payload, actor=actor, if_match=if_match
    )
    await session.commit()
    website_leads_client.push_status(org_id, lead)
    _etag(response, lead)
    return lead


@router.post(
    "/{lead_id}/reopen", response_model=LeadResponse,
    dependencies=[CAN_WRITE],
)
async def reopen_lead(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> LeadResponse:
    """Reopen a disqualified lead that was never qualified: contacted if a call was logged, else new."""
    lead = await LeadService.reopen_lead(session, org_id, lead_id, actor, if_match)
    await session.commit()
    website_leads_client.push_status(org_id, lead)
    _etag(response, lead)
    return lead


@router.post(
    "/{lead_id}/find-contact", response_model=FindContactResult,
    dependencies=[Depends(require_permission(PROSPECT_SPEND_CREDITS)), CAN_WRITE],
)
async def find_lead_contact(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    apollo: Apollo,
) -> FindContactResult:
    """
    Look the lead's contact up in Apollo (1 credit) and fill its blank email and company, writing a
    `details_changed` event. The person handling the lead or a sales manager; refused once the lead
    is qualified (LEAD_DETAILS_FROZEN) or when it already has an email (FIND_CONTACT_NOTHING_TO_FILL).
    A lead searched before returns as it is (`already_searched`) without asking or spending again.
    Open to the prospecting organization only.
    """
    return await prospect_contact.find_lead_contact(session, org_id, lead_id, actor, apollo)


@router.post(
    "/{lead_id}/enrich", response_model=LeadEnrichResult,
    dependencies=[CAN_SPEND_CREDITS, CAN_WRITE, Depends(_require_mobile_permission_if_requested)],
)
async def enrich_lead(
    lead_id: uuid.UUID,
    payload: LeadEnrichRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    apollo: Apollo,
) -> LeadEnrichResult:
    """
    Enrich a lead through Apollo (1 credit, or up to 9 with `mobile=true` when the lead has no phone).
    Fills blank name, email, and company only; stores extra details in `lead_enrichments` and writes an
    `enriched` event. Never pays twice for the same kind of lookup.
    """
    return await lead_enrichment.enrich_lead(session, org_id, lead_id, actor, apollo, mobile=payload.mobile)


@router.post(
    "/{lead_id}/enrich/poll", response_model=LeadEnrichResult,
    dependencies=[CAN_REVEAL_MOBILE, CAN_WRITE],
)
async def poll_lead_enrichment_mobile(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    apollo: Apollo,
) -> LeadEnrichResult:
    """Poll a lead's pending Apollo mobile reveal (free). Settles credits when the result arrives."""
    return await lead_enrichment.poll_lead_mobile(session, org_id, lead_id, actor, apollo)


@router.get(
    "/{lead_id}/enrichment", response_model=Optional[LeadEnrichmentResponse],
    dependencies=[CAN_READ],
)
async def get_lead_enrichment(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Optional[LeadEnrichmentResponse]:
    """Retrieve the Apollo enrichment details stored beside a lead, or null if not yet enriched."""
    return await lead_enrichment.get_lead_enrichment(session, org_id, lead_id)


@router.get(
    "/{lead_id}/deletion-impact",
    response_model=DeletionImpact,
    dependencies=[CLIENT_ADMIN],
)
async def get_lead_deletion_impact(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    cleanup: SubjectCleanup,
) -> DeletionImpact:
    """Preview everything that will be deleted or unlinked if this lead is permanently deleted."""
    return await lead_deletion_impact(session, org_id, lead_id, cleanup)


@router.delete(
    "/{lead_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CLIENT_ADMIN],
)
async def delete_lead(
    lead_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    cleanup: SubjectCleanup,
) -> Response:
    """Permanently delete a lead and its history, keeping any converted opportunity or customer."""
    await remove_lead(session, actor, lead_id, cleanup)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
