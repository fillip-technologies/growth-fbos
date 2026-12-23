import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import Authorization, CurrentActor, DatabaseSession, Delivery, Documents, OrgId, require_permission
from exceptions import PermissionDeniedError
import permissions
from schemas.amc import AmcAddRequest, AmcResponse
from schemas.common import PageResponse
from schemas.contract import ContractCancel, ContractCreate, ContractEmailSent, ContractResponse, ContractUpdate, SignedDocumentSet
from schemas.customer_email import CustomerEmailCreate, CustomerEmailDraft
from models.contract import Contract
from services import contract_email_service, notifications
from services.retainer_changes import end_review_task, sync_review_task
from services.contract_service import ContractService

router = APIRouter(prefix="/contracts", tags=["contracts"])

CAN_READ = Depends(require_permission("revenue.contract.read"))
CAN_WRITE = Depends(require_permission("revenue.contract.write"))
CAN_WRITE_AMC = Depends(require_permission(permissions.AMC_WRITE))


@router.get(
    "",
    response_model=PageResponse[ContractResponse],
    dependencies=[CAN_READ],
)
async def list_contracts(
    session: DatabaseSession,
    org_id: OrgId,
    client_id: Optional[uuid.UUID] = Query(None, description="Filter by client id"),
    opportunity_id: Optional[uuid.UUID] = Query(None, description="Filter by opportunity id"),
    status: Optional[str] = Query(
        None, description="Filter by status: pending_signature, active, completed, terminated, expired, cancelled"
    ),
    q: Optional[str] = Query(None, description="Contract number, customer or opportunity name contains (2 characters or more)"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[ContractResponse]:
    """List contracts, e.g. one client's or the one made from an opportunity."""
    return await ContractService.list_contracts(
        session=session,
        org_id=org_id,
        client_id=client_id,
        opportunity_id=opportunity_id,
        status=status,
        limit=limit,
        cursor=cursor,
        page=page,
        q=q,
    )


@router.post(
    "", response_model=ContractResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_contract(
    payload: ContractCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ContractResponse:
    """Create a contract from an accepted quotation with 100% payment terms validation."""
    if payload.amcs and not actor.has(permissions.AMC_WRITE):
        raise PermissionDeniedError(permissions.AMC_WRITE)
    contract = await ContractService.create_contract(
        session=session,
        org_id=org_id,
        payload=payload,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{contract.version}"'
    response.headers["Location"] = f"/api/revenue/v1/contracts/{contract.id}"
    return contract


@router.post(
    "/{contract_id}/amcs",
    response_model=AmcResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE_AMC],
)
async def add_amc_to_contract(
    contract_id: uuid.UUID,
    payload: AmcAddRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> AmcResponse:
    """Add an AMC later for a quotation line on an existing sale contract."""
    amc = await ContractService.add_amc(
        session=session,
        org_id=org_id,
        contract_id=contract_id,
        payload=payload,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{amc.version}"'
    response.headers["Location"] = f"/api/revenue/v1/amcs/{amc.id}"
    return amc


@router.get(
    "/{contract_id}", response_model=ContractResponse,
    dependencies=[CAN_READ],
)
async def get_contract(
    contract_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> ContractResponse:
    """Get contract details with payment schedule terms."""
    contract = await ContractService.get_contract(
        session=session,
        contract_id=contract_id,
        org_id=org_id,
    )
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.patch(
    "/{contract_id}", response_model=ContractResponse,
    dependencies=[CAN_WRITE],
)
async def correct_contract(
    contract_id: uuid.UUID,
    payload: ContractUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    delivery: Delivery,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ContractResponse:
    """
    Correct the dates, payment terms or SLA tier before anything is invoiced (pending signature or
    active). An active contract's planned payments are made again; refused while one is ready to bill.
    The customer's PO number and date may be set or corrected even after invoicing.
    """
    contract = await ContractService.correct_contract(
        session=session,
        org_id=org_id,
        contract_id=contract_id,
        payload=payload,
        if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    # A corrected start date moves the yearly review of an open-ended retainer (best effort).
    await sync_review_task(delivery, session, await session.get(Contract, contract_id))
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.post(
    "/{contract_id}/cancel", response_model=ContractResponse,
    dependencies=[CAN_WRITE],
)
async def cancel_contract(
    contract_id: uuid.UUID,
    payload: ContractCancel,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    delivery: Delivery,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ContractResponse:
    """
    Cancel a contract made by mistake: nothing invoiced and no project linked. Its unbilled payments
    are cancelled and its quotation can be made into a contract again.
    """
    contract = await ContractService.cancel_contract(
        session=session,
        org_id=org_id,
        contract_id=contract_id,
        payload=payload,
        if_match=if_match,
        delivery=delivery,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    await end_review_task(delivery, session, await session.get(Contract, contract_id))
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.put(
    "/{contract_id}/signed-document", response_model=ContractResponse,
    dependencies=[CAN_WRITE],
)
async def set_signed_document(
    contract_id: uuid.UUID,
    payload: SignedDocumentSet,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    authorization: Authorization,
    documents: Documents,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ContractResponse:
    """
    Mark an uploaded document as the signed copy. Upload it to the documents service first,
    linked to `revenue.contract` / this id; activation requires it.
    """
    contract = await ContractService.set_signed_document(
        session=session,
        contract_id=contract_id,
        org_id=org_id,
        document_id=payload.document_id,
        if_match=if_match,
        documents=documents,
        authorization=authorization,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.post(
    "/{contract_id}/activate", response_model=ContractResponse,
    dependencies=[CAN_WRITE],
)
async def activate_contract(
    contract_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    delivery: Delivery,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ContractResponse:
    """Activate a contract whose signed copy is attached, starting delivery and billing."""
    contract = await ContractService.activate_contract(
        session=session,
        contract_id=contract_id,
        org_id=org_id,
        if_match=if_match,
        actor_user_id=actor.user_id,
    )
    await session.commit()
    # A running open-ended retainer is reviewed with the customer every year (B7, best effort).
    await sync_review_task(delivery, session, await session.get(Contract, contract_id))
    response.headers["ETag"] = f'"{contract.version}"'
    return contract


@router.get(
    "/{contract_id}/email-draft", response_model=CustomerEmailDraft,
    dependencies=[CAN_READ],
)
async def get_contract_email_draft(
    contract_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> CustomerEmailDraft:
    """What the send-by-email form starts from: the sender, the customer's contacts, a subject and message."""
    return await contract_email_service.build_draft(session, org_id, actor, contract_id)


@router.post(
    "/{contract_id}/emails", response_model=ContractEmailSent, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def email_contract(
    contract_id: uuid.UUID,
    payload: CustomerEmailCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    authorization: Authorization,
    documents: Documents,
) -> ContractEmailSent:
    """Email the contract and the files chosen from it (e.g. for signing) to the customer. Its status stays."""
    result = await contract_email_service.send(session, org_id, actor, documents, authorization, contract_id, payload)
    await session.commit()
    await notifications.customer_document_emailed(
        session, actor, kind="contract", record_id=contract_id, number=result.contract.contract_no,
        title=result.subject, client_id=result.contract.client.id, client_name=result.contract.client.name,
        opportunity_id=result.contract.opportunity_id, to=result.to,
    )
    return result
