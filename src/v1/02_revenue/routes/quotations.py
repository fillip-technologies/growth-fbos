from datetime import date
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import (
    Authorization, CurrentActor, DatabaseSession, Documents, OrgId, get_control_client, get_identity_client,
    require_permission,
)
from exceptions import PermissionDeniedError
from schemas.amc import QuotationAmcChoicesResponse
from services.amc_plans import AmcPlanService
from services.control_client import ControlClient
from services.identity_client import Actor, IdentityClient
from services.quotation_approvals import QuotationApprovals
from schemas.quotation import (
    QuotationEmailCreate,
    QuotationEmailDraft,
    QuotationEmailSent,
    QuotationChangeRequest,
    QuotationEventResponse,
    QuotationItemsReplace,
    QuotationListItem,
    QuotationReject,
    QuotationResponse,
    QuotationSendBack,
    QuotationUpdate,
    QuotationValidityUpdate,
    QuotationWithdrawal,
)
from services import notifications, quotation_documents, quotation_email_service, quotation_events
from services.lead_service import lead_of_opportunity
from services.website_leads_client import website_leads_client
from services.documents_client import SubjectRef
from schemas.common import PageResponse
from services.quotation_service import QuotationService, get_quote_in_org, list_quotations

router = APIRouter(prefix="/quotations", tags=["quotations"])

CAN_READ = Depends(require_permission("revenue.opportunity.read"))
CAN_WRITE = Depends(require_permission("revenue.opportunity.write"))
# Approving or sending back a discount: anyone who can see the quotation reaches the route, and
# control decides whether they are its approver (the head of the owner's unit, the holders of
# revenue.quotation.approve above 20%, a delegate). Gap plan C4.4.
CAN_DECIDE = CAN_READ


async def require_quotation_amc_choices_read(actor: CurrentActor) -> Actor:
    """Onboarding (revenue.contract.write) and quotation readers both inspect AMC choices."""
    if not (actor.has("revenue.opportunity.read") or actor.has("revenue.contract.write")):
        raise PermissionDeniedError("revenue.opportunity.read")
    return actor


def get_approvals(
    actor: CurrentActor,
    control: ControlClient = Depends(get_control_client),
    identity: IdentityClient = Depends(get_identity_client),
) -> QuotationApprovals:
    return QuotationApprovals(control=control, identity=identity, actor=actor)


Approvals = Depends(get_approvals)


@router.get("", response_model=PageResponse[QuotationListItem], dependencies=[CAN_READ])
async def list_all_quotations(
    session: DatabaseSession,
    org_id: OrgId,
    status_filter: Optional[str] = Query(
        None, alias="status", description="Comma-separated, e.g. pending_approval or sent,changes_requested"
    ),
    client_id: Optional[uuid.UUID] = Query(None, description="Filter by client id"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
) -> PageResponse[QuotationListItem]:
    """Quotations across opportunities, newest first: e.g. those waiting for approval."""
    statuses = [s.strip() for s in status_filter.split(",") if s.strip()] if status_filter else None
    return await list_quotations(session, org_id, statuses=statuses, client_id=client_id, limit=limit, cursor=cursor)


@router.get(
    "/{quotation_id}", response_model=QuotationResponse,
    dependencies=[CAN_READ],
)
async def get_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> QuotationResponse:
    """Get a quotation revision details."""
    quotation = await QuotationService.get_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
    )
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.get(
    "/{quotation_id}/amc-choices",
    response_model=QuotationAmcChoicesResponse,
    dependencies=[Depends(require_quotation_amc_choices_read)],
)
async def get_quotation_amc_choices(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    start_date: Optional[date] = Query(None, description="Sale/contract start date (YYYY-MM-DD)"),
) -> QuotationAmcChoicesResponse:
    """List AMC plan choices, prices and start/end dates for quotation lines with AMC options."""
    return await AmcPlanService.get_quotation_amc_choices(
        session=session, org_id=org_id, quotation_id=quotation_id, start_date=start_date
    )


@router.patch(
    "/{quotation_id}", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def update_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Rename the option (`name`), or make it the opportunity's main quotation (`is_main: true`)."""
    quotation = await QuotationService.update_quotation(
        session=session, quotation_id=quotation_id, org_id=org_id, payload=payload, if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.put(
    "/{quotation_id}/items", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def replace_quotation_items(
    quotation_id: uuid.UUID,
    payload: QuotationItemsReplace,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Replace line items on a draft quotation and recalculate totals."""
    quotation = await QuotationService.replace_quotation_items(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        payload=payload,
        if_match=if_match,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/submit", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def submit_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    approvals: QuotationApprovals = Approvals,
) -> QuotationResponse:
    """
    Submit the quotation. A discount over the organization's limit (finance settings
    `quotation_approval_discount_pct`, default 10%) waits for approval (`pending_approval`); 503
    APPROVALS_UNAVAILABLE when approvals can't be reached, and nothing changes.
    """
    quotation = await QuotationService.submit_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        if_match=if_match,
        actor_user_id=actor.user_id,
        approvals=approvals,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/approve",
    response_model=QuotationResponse,
    dependencies=[CAN_DECIDE],
)
async def approve_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: QuotationApprovals = Approvals,
) -> QuotationResponse:
    """
    Approve a quotation held for its discount. Status `approved` once every approval the policy
    asks for is in; until then it stays `pending_approval`. 403 SELF_APPROVAL_NOT_ALLOWED for the
    submitter or the opportunity owner, 403 NOT_ALLOWED_TO_DECIDE for someone who isn't its approver.
    """
    quotation = await QuotationService.approve_quotation(
        session=session, quotation_id=quotation_id, org_id=org_id, if_match=if_match, actor_user_id=actor.user_id,
        approvals=approvals,
    )
    await session.commit()
    if quotation.status == "approved":
        await notifications.quotation_approved(session, actor, quotation)
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/send-back",
    response_model=QuotationResponse,
    dependencies=[CAN_DECIDE],
)
async def send_back_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationSendBack,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: QuotationApprovals = Approvals,
) -> QuotationResponse:
    """
    Send a quotation held for its discount back to its author: status `draft`, the reason in
    `status_note`. Submitting it again asks for approval afresh. Same approver rules as approve.
    """
    quotation = await QuotationService.send_back_quotation(
        session=session, quotation_id=quotation_id, org_id=org_id, reason=payload.reason, if_match=if_match,
        actor_user_id=actor.user_id, approvals=approvals,
    )
    await session.commit()
    await notifications.quotation_sent_back(session, actor, quotation, payload.reason)
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/send", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def send_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    authorization: Authorization,
    documents: Documents,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    approvals: QuotationApprovals = Approvals,
) -> QuotationResponse:
    """
    Send the quotation: marked sent and frozen, its PDF stored as the customer's copy. A draft
    whose discount is over the organization's limit goes for approval instead (status `pending_approval`).
    """
    quotation = await QuotationService.send_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        if_match=if_match,
        actor_user_id=actor.user_id,
        approvals=approvals,
    )
    if quotation.status == "sent":
        quote = await get_quote_in_org(session, org_id, quotation_id)
        await quotation_documents.store_final_pdf(session, org_id, quote, documents, authorization)
        quotation = quotation.model_copy(update={"pdf_document_id": quote.pdf_document_id, "pdf_version_no": quote.pdf_version_no})
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/revise", response_model=QuotationResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def revise_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    authorization: Authorization,
    documents: Documents,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> QuotationResponse:
    """Create revision N+1 of this quotation and supersede the current one; its documents carry over."""
    quotation = await QuotationService.revise_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        actor_user_id=actor.user_id,
    )
    # Before the commit: if documents can't be reached the revision isn't created, rather
    # than created without its files.
    await documents.copy_links(
        authorization,
        org_id,
        source=SubjectRef("revenue.quotation", quotation_id),
        target=SubjectRef("revenue.quotation", quotation.id),
        target_label=f"{quotation.quote_no} rev {quotation.revision_no}",
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/accept", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def accept_quotation(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> QuotationResponse:
    """Record client acceptance and advance opportunity to won."""
    quotation = await QuotationService.accept_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    await notifications.deal_won(session, actor, quotation)
    lead = await lead_of_opportunity(session, org_id, quotation.opportunity_id)
    if lead and lead.status == "converted":
        website_leads_client.push_status(org_id, lead)
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/reject", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def reject_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationReject,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Record client rejection with reason and negotiation notes."""
    quotation = await QuotationService.reject_quotation(
        session=session,
        quotation_id=quotation_id,
        org_id=org_id,
        payload=payload,
        if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/change-requests", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def request_quotation_changes(
    quotation_id: uuid.UUID,
    payload: QuotationChangeRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Record that the customer asked for changes to a sent quotation (what they asked, in `note`)."""
    quotation = await QuotationService.request_changes(
        session=session, quotation_id=quotation_id, org_id=org_id, payload=payload, if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.post(
    "/{quotation_id}/withdrawal", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def withdraw_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationWithdrawal,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Take a quotation back before the customer has answered it, with the reason."""
    quotation = await QuotationService.withdraw_quotation(
        session=session, quotation_id=quotation_id, org_id=org_id, payload=payload, if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.patch(
    "/{quotation_id}/validity", response_model=QuotationResponse,
    dependencies=[CAN_WRITE],
)
async def update_quotation_validity(
    quotation_id: uuid.UUID,
    payload: QuotationValidityUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationResponse:
    """Change how long an open quotation is valid for (today or later); its status stays."""
    quotation = await QuotationService.update_validity(
        session=session, quotation_id=quotation_id, org_id=org_id, payload=payload, if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{quotation.version}"'
    return quotation


@router.get(
    "/{quotation_id}/events", response_model=list[QuotationEventResponse],
    dependencies=[CAN_READ],
)
async def list_quotation_events(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[QuotationEventResponse]:
    """The quotation's history, oldest first."""
    await get_quote_in_org(session, org_id, quotation_id)
    return await quotation_events.list_events(session, org_id, quotation_id)


@router.get(
    "/{quotation_id}/pdf",
    dependencies=[CAN_READ],
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The quotation as a PDF"}},
)
async def quotation_pdf(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    authorization: Authorization,
    documents: Documents,
) -> Response:
    """
    The PDF: before it is sent, a preview marked "Draft" (not stored); once sent, the copy the
    customer got.
    """
    content, name = await quotation_documents.pdf_for_viewing(session, org_id, quotation_id, documents, authorization)
    return Response(content=content, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"'})


@router.get(
    "/{quotation_id}/email-draft", response_model=QuotationEmailDraft,
    dependencies=[CAN_READ],
)
async def get_quotation_email_draft(
    quotation_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> QuotationEmailDraft:
    """What the send-by-email form starts from: the sender, the customer's contacts, a subject and message."""
    return await quotation_email_service.build_draft(session, org_id, actor, quotation_id)


@router.post(
    "/{quotation_id}/emails", response_model=QuotationEmailSent, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def email_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationEmailCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    authorization: Authorization,
    documents: Documents,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> QuotationEmailSent:
    """
    Email the quotation and the files chosen from it to the customer. A draft or approved
    quotation is marked sent too (If-Match required); nothing changes unless the mail left.
    """
    result = await quotation_email_service.send(
        session, org_id, actor, documents, authorization, quotation_id, payload, if_match
    )
    await session.commit()
    await notifications.customer_document_emailed(
        session, actor, kind="quotation", record_id=quotation_id, number=result.quotation.quote_no,
        title=result.subject, client_id=result.quotation.client.id, client_name=result.quotation.client.name,
        opportunity_id=result.quotation.opportunity_id, to=result.to,
    )
    response.headers["ETag"] = f'"{result.quotation.version}"'
    return result
