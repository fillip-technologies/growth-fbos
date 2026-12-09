import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, require_permission
from permissions import TENDER_READ, TENDER_WRITE
from schemas.common import PageResponse
from schemas.tender import (
    TenderChecklistSet,
    TenderCreate,
    TenderDecision,
    TenderDocumentCreate,
    TenderDocumentResponse,
    TenderDocumentUpdate,
    TenderEmdUpdate,
    TenderOutcome,
    TenderResponse,
    TenderSubmit,
    TenderSummaryResponse,
    TenderUpdate,
)
from services import tender_service

router = APIRouter(prefix="/tenders", tags=["tenders"])

CAN_READ = Depends(require_permission(TENDER_READ))
CAN_WRITE = Depends(require_permission(TENDER_WRITE))


def _etag(response: Response, tender: TenderResponse) -> TenderResponse:
    response.headers["ETag"] = f'"{tender.version}"'
    return tender


@router.get("", response_model=PageResponse[TenderResponse], dependencies=[CAN_READ])
async def list_tenders(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    bid_decision: Optional[str] = Query(None),
    emd_status: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    owner_user_id: Optional[uuid.UUID] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[TenderResponse]:
    """List tenders for the organization with lifecycle, decision, EMD, client and search filters."""
    return await tender_service.list_tenders(
        session,
        org_id,
        status=status_,
        bid_decision=bid_decision,
        emd_status=emd_status,
        client_id=client_id,
        owner_user_id=owner_user_id,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get("/summary", response_model=TenderSummaryResponse, dependencies=[CAN_READ])
async def tender_summary(session: DatabaseSession, org_id: OrgId) -> TenderSummaryResponse:
    """Tender pipeline counts, win rate percentage, total awarded value, and held EMD amount."""
    return await tender_service.summary(session, org_id)


@router.post("", response_model=TenderResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_tender(
    payload: TenderCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Create a tender record in draft status."""
    tender = await tender_service.create_tender(session, org_id, actor.user_id, payload)
    await session.commit()
    return _etag(response, tender)


@router.get("/{tender_id}", response_model=TenderResponse, dependencies=[CAN_READ])
async def get_tender(
    tender_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> TenderResponse:
    """Fetch full tender details including checklist items, document pack, and timeline events."""
    return _etag(response, await tender_service.get_tender_response(session, org_id, tender_id))


@router.patch("/{tender_id}", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def update_tender(
    tender_id: uuid.UUID,
    payload: TenderUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TenderResponse:
    """Update tender details or draft bid preparation notes (requires If-Match ETag)."""
    tender = await tender_service.update_tender(session, org_id, actor.user_id, tender_id, payload, if_match)
    await session.commit()
    return _etag(response, tender)


@router.put("/{tender_id}/checklist", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def set_tender_checklist(
    tender_id: uuid.UUID,
    payload: TenderChecklistSet,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Replace the bid/no-bid eligibility checklist items on a tender."""
    tender = await tender_service.set_checklist(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return _etag(response, tender)


@router.post(
    "/{tender_id}/documents",
    response_model=TenderDocumentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_tender_document(
    tender_id: uuid.UUID,
    payload: TenderDocumentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> TenderDocumentResponse:
    """Add an item to the tender's submission document pack (optionally linked to Documents)."""
    doc = await tender_service.add_document(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return doc


@router.patch("/{tender_id}/documents/{doc_item_id}", response_model=TenderDocumentResponse, dependencies=[CAN_WRITE])
async def update_tender_document(
    tender_id: uuid.UUID,
    doc_item_id: uuid.UUID,
    payload: TenderDocumentUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> TenderDocumentResponse:
    """Link a Document ID or mark a document pack item as submitted."""
    doc = await tender_service.update_document(session, org_id, actor.user_id, tender_id, doc_item_id, payload)
    await session.commit()
    return doc


@router.delete("/{tender_id}/documents/{doc_item_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def remove_tender_document(
    tender_id: uuid.UUID,
    doc_item_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> Response:
    """Remove an item from the tender document pack."""
    await tender_service.remove_document(session, org_id, actor.user_id, tender_id, doc_item_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{tender_id}/decision", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def decide_tender(
    tender_id: uuid.UUID,
    payload: TenderDecision,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Record the bid/no-bid decision (`go` -> preparing, `no_go` -> no_bid)."""
    tender = await tender_service.record_decision(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return _etag(response, tender)


@router.post("/{tender_id}/emd", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def track_tender_emd(
    tender_id: uuid.UUID,
    payload: TenderEmdUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Update EMD deposit mode, payment status, refund, or forfeiture."""
    tender = await tender_service.update_emd(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return _etag(response, tender)


@router.post("/{tender_id}/submit", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def submit_tender_bid(
    tender_id: uuid.UUID,
    payload: TenderSubmit,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Submit technical & financial bids once bid decision is 'go' and required documents are submitted."""
    tender = await tender_service.submit_bid(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return _etag(response, tender)


@router.post("/{tender_id}/outcome", response_model=TenderResponse, dependencies=[CAN_WRITE])
async def record_tender_outcome(
    tender_id: uuid.UUID,
    payload: TenderOutcome,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> TenderResponse:
    """Record tender outcome (`shortlisted`, `won`, `lost`, or `cancelled`) and mark paid EMD as refund_due."""
    tender = await tender_service.record_outcome(session, org_id, actor.user_id, tender_id, payload)
    await session.commit()
    return _etag(response, tender)
