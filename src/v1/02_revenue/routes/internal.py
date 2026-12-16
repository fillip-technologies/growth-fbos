from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from dependencies import CurrentActor, DatabaseSession, Delivery, Identity, verify_internal_caller
from exceptions import InvalidDateRangeError, SubjectNotFoundError
from models.client import Client
from models.contract import Contract
from models.invoice import Invoice
from schemas.revenue_feed import ReportRowsResponse, RevenueActualListResponse, RevenueActualRow
from schemas.activity import ActivityResponse, InternalActivityCreate
from schemas.amc import AmcCoverageResponse, AmcUsageEntryResponse, InternalAmcUsageCreate
from schemas.billing import BillingMilestoneReached, BillingMilestoneReachedResponse
from schemas.subject_access import SubjectAccessResponse
from services import amc_usage, notifications, subject_cleanup
from services.activity_service import log_from_source
from services.billing_schedule_service import BillingScheduleService
from services.invoice_service import InvoiceService
from services.revenue_rules import REVENUE_DOC_TYPES, UNISSUED_STATUSES
from services.subject_access_service import check_subject_access

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.get(
    "/subject-access/{subject_type}/{subject_id}",
    response_model=SubjectAccessResponse,
    summary="May the caller see / attach documents to this record? (internal)",
    description=(
        "Asked by the documents service with the user's forwarded credentials. 200 when allowed; "
        "404 for an unknown or other-organization record, 403 without the permission, "
        "409 SUBJECT_LOCKED when the record is closed to new files."
    ),
)
async def get_subject_access(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    action: Literal["read", "attach"] = Query("read"),
) -> SubjectAccessResponse:
    return await check_subject_access(session, actor, subject_type, subject_id, action)


@router.post(
    "/activities",
    response_model=ActivityResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Log an activity from another service's record (internal)",
    description=(
        "Delivery logs a finished sales task (a call, an email, a meeting) on the lead, opportunity or "
        "contract it was about. Once per source: the same source again answers 200 with that activity."
    ),
)
async def log_activity_from_source(payload: InternalActivityCreate, session: DatabaseSession, response: Response) -> ActivityResponse:
    activity, created = await log_from_source(session, payload)
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.commit()
    return activity


@router.post(
    "/billing-milestones/reached",
    response_model=BillingMilestoneReachedResponse,
    summary="A project's billing milestone was reached: its payments are ready to bill (internal)",
    description=(
        "Delivery says a billing milestone of the contract's project was accepted (milestone_type milestone, "
        "with its code), or the project was completed (on_completion). The contract's planned payments due on "
        "that milestone (code matched trimmed, case-insensitive) or on completion become ready to bill, and "
        "whoever may edit billing schedules is told. Ready, invoiced and cancelled payments are left alone, so "
        "the same event again changes nothing. Answers the payments it changed (none is not an error)."
    ),
)
async def billing_milestone_reached(
    payload: BillingMilestoneReached, session: DatabaseSession, identity: Identity
) -> BillingMilestoneReachedResponse:
    lines = await BillingScheduleService.mark_milestone_reached(session, payload)
    await session.commit()
    await notifications.payments_ready_to_bill(session, identity, payload, lines)
    return BillingMilestoneReachedResponse(data=lines)


@router.get(
    "/revenue-actuals",
    response_model=RevenueActualListResponse,
    summary="Revenue earned in a window: issued documents net of tax (internal)",
    description=(
        "Read by the management service to mirror revenue against its budgets. One row per issued tax "
        "invoice or debit note (positive) and credit note (negative), dated by its issue date, at its "
        "taxable value: GST collected is owed to the government, not earned. Issued documents never "
        "change, and the document id is stable, so the same window can be asked for again."
    ),
)
async def list_revenue_actuals(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
) -> RevenueActualListResponse:
    if to_date < from_date:
        raise InvalidDateRangeError("'to' must be on or after 'from'")
    documents = (
        await session.execute(
            select(Invoice)
            .where(
                Invoice.organization_id == organization_id,
                Invoice.doc_type.in_(REVENUE_DOC_TYPES),
                Invoice.status.not_in(UNISSUED_STATUSES),
                Invoice.issue_date >= from_date,
                Invoice.issue_date <= to_date,
            )
            .order_by(Invoice.issue_date, Invoice.id)
        )
    ).scalars().all()
    return RevenueActualListResponse(
        data=[
            RevenueActualRow(
                id=doc.id,
                doc_type=doc.doc_type,
                occurred_on=doc.issue_date,
                amount=float(-doc.taxable_total if doc.doc_type == "credit_note" else doc.taxable_total),
                currency=doc.currency,
            )
            for doc in documents
        ]
    )


class InternalClientRef(BaseModel):
    id: uuid.UUID
    code: str
    external_ref: Optional[str] = None
    name: str
    status: str


class InternalClientListResponse(BaseModel):
    data: list[InternalClientRef]


@router.get(
    "/clients/by-code",
    response_model=InternalClientListResponse,
    summary="Customers of an organization looked up by code or external_ref (internal)",
)
async def list_clients_by_code(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    code: list[str] = Query(...),
) -> InternalClientListResponse:
    """Delivery checks imported projects' customer_code against Revenue's customers."""
    wanted = list(dict.fromkeys(c.strip() for c in code if c.strip()))[:200]
    if not wanted:
        return InternalClientListResponse(data=[])
    lower_wanted = {c.lower() for c in wanted}
    clients = (
        await session.execute(
            select(Client).where(
                Client.organization_id == organization_id,
                or_(func.lower(Client.code).in_(lower_wanted), Client.external_ref.in_(wanted)),
            )
        )
    ).scalars().all()
    return InternalClientListResponse(
        data=[
            InternalClientRef(id=c.id, code=c.code, external_ref=c.external_ref, name=c.name, status=c.status)
            for c in clients
        ]
    )


class InternalContractRef(BaseModel):
    id: uuid.UUID
    contract_no: str
    status: str
    client_id: uuid.UUID
    deal_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None


class InternalContractListResponse(BaseModel):
    data: list[InternalContractRef]


@router.get(
    "/contracts/by-number",
    response_model=InternalContractListResponse,
    summary="Contracts of an organization looked up by contract number (internal)",
)
async def list_contracts_by_number(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    number: list[str] = Query(...),
) -> InternalContractListResponse:
    """Delivery links imported projects to their contracts by the contract_no column (matched
    case-insensitively). At most 200 numbers per call; unknown numbers are left out."""
    wanted = {n.strip().lower() for n in number if n.strip()}
    if not wanted:
        return InternalContractListResponse(data=[])
    wanted = set(sorted(wanted)[:200])
    contracts = (
        await session.execute(
            select(Contract).where(
                Contract.organization_id == organization_id, func.lower(Contract.contract_no).in_(wanted)
            )
        )
    ).scalars().all()
    return InternalContractListResponse(
        data=[
            InternalContractRef(
                id=c.id, contract_no=c.contract_no, status=c.status, client_id=c.client_id,
                deal_id=c.deal_id, opportunity_id=c.opportunity_id,
            )
            for c in contracts
        ]
    )


class ClientRef(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    status: str


class ClientRefsResponse(BaseModel):
    data: list[ClientRef]


@router.get(
    "/clients/refs",
    response_model=ClientRefsResponse,
    summary="Customers of an organization looked up by ID (internal)",
)
async def list_client_refs(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    id: Optional[list[uuid.UUID]] = Query(None),
) -> ClientRefsResponse:
    """Assets verifies client-scoped vault secrets and names customers by id."""
    wanted = list(dict.fromkeys(id or []))[:200]
    if not wanted:
        return ClientRefsResponse(data=[])
    rows = (
        await session.execute(
            select(Client.id, Client.code, Client.name, Client.status).where(
                Client.organization_id == organization_id,
                Client.id.in_(wanted),
            )
        )
    ).all()
    return ClientRefsResponse(
        data=[
            ClientRef(id=client_id, code=code, name=name, status=client_status)
            for client_id, code, name, client_status in rows
        ]
    )


@router.get(
    "/report-rows/{source}",
    response_model=ReportRowsResponse,
    summary="Sales report rows filtered by the requesting user's invoice visibility (internal, RB-4a)",
)
async def list_report_rows(
    source: str,
    session: DatabaseSession,
    identity: Identity,
    delivery: Delivery,
    organization_id: uuid.UUID = Query(...),
    user_id: uuid.UUID = Query(...),
    issue_from: Optional[date] = Query(None),
    issue_to: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    customer: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    after: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
) -> ReportRowsResponse:
    if source != "sales":
        raise SubjectNotFoundError(source)
    actor = await identity.resolve_user_grants(user_id, organization_id)
    rows, next_after = await InvoiceService.list_sales_report_rows(
        session,
        organization_id,
        actor,
        delivery=delivery,
        issue_from=issue_from,
        issue_to=issue_to,
        status=status,
        customer=customer,
        client_id=client_id,
        after=after,
        limit=limit,
    )
    return ReportRowsResponse(rows=rows, next_after=next_after)


class RecordOwnerResponse(BaseModel):
    owner_user_id: Optional[uuid.UUID] = None


@router.get(
    "/record-owner",
    response_model=RecordOwnerResponse,
    summary="Who owns a sales/client record (internal)",
)
async def get_record_owner(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    subject_type: str = Query(..., max_length=50),
    subject_id: uuid.UUID = Query(...),
) -> RecordOwnerResponse:
    """Delivery asks Revenue who owns a lead, opportunity, client, quotation, contract, deal or client subscription."""
    from models.collection import CollectionCase
    from models.contract import Contract
    from models.deal import Deal
    from models.campaign import AdCampaign
    from models.lead import Lead
    from models.opportunity import Opportunity
    from models.quotation import Quotation
    from models.renewal import Renewal
    from models.tender import Tender

    kind = subject_type.strip().lower().removeprefix("revenue.")
    owner_id: Optional[uuid.UUID] = None
    if kind == "lead":
        owner_id = await session.scalar(
            select(Lead.owner_user_id).where(Lead.id == subject_id, Lead.organization_id == organization_id)
        )
    elif kind in ("client", "customer"):
        owner_id = await session.scalar(
            select(Client.owner_user_id).where(Client.id == subject_id, Client.organization_id == organization_id)
        )
    elif kind == "opportunity":
        owner_id = await session.scalar(
            select(Opportunity.owner_user_id).where(
                Opportunity.id == subject_id, Opportunity.organization_id == organization_id
            )
        )
    elif kind == "deal":
        owner_id = await session.scalar(
            select(Deal.owner_user_id).where(Deal.id == subject_id, Deal.organization_id == organization_id)
        )
    elif kind == "collection":
        owner_id = await session.scalar(
            select(CollectionCase.owner_user_id).where(
                CollectionCase.id == subject_id, CollectionCase.organization_id == organization_id
            )
        )
    elif kind == "renewal":
        owner_id = await session.scalar(
            select(Renewal.owner_user_id).where(Renewal.id == subject_id, Renewal.organization_id == organization_id)
        )
    elif kind == "tender":
        owner_id = await session.scalar(
            select(Tender.owner_user_id).where(Tender.id == subject_id, Tender.organization_id == organization_id)
        )
    elif kind in ("campaign", "ad_campaign"):
        owner_id = await session.scalar(
            select(AdCampaign.owner_user_id).where(
                AdCampaign.id == subject_id, AdCampaign.organization_id == organization_id
            )
        )
    elif kind == "quotation":
        row = (
            await session.execute(
                select(Opportunity.owner_user_id, Client.owner_user_id)
                .select_from(Quotation)
                .join(Client, Client.id == Quotation.client_id)
                .outerjoin(Opportunity, Opportunity.id == Quotation.opportunity_id)
                .where(Quotation.id == subject_id, Client.organization_id == organization_id)
            )
        ).first()
        if row is not None:
            owner_id = row[0] or row[1]
    elif kind == "client_service":
        from models.client_service import ClientServiceRecord

        owner_id = await session.scalar(
            select(Client.owner_user_id)
            .join(ClientServiceRecord, ClientServiceRecord.client_id == Client.id)
            .where(ClientServiceRecord.id == subject_id, ClientServiceRecord.organization_id == organization_id)
        )
    elif kind == "contract":
        row = (
            await session.execute(
                select(Opportunity.owner_user_id, Client.owner_user_id)
                .select_from(Contract)
                .join(Client, Client.id == Contract.client_id)
                .outerjoin(Opportunity, Opportunity.id == Contract.opportunity_id)
                .where(Contract.id == subject_id, Contract.organization_id == organization_id)
            )
        ).first()
        if row is not None:
            owner_id = row[0] or row[1]
    elif kind == "amc":
        from models.amc import Amc

        row = (
            await session.execute(
                select(Amc.owner_user_id, Client.owner_user_id)
                .select_from(Amc)
                .join(Client, Client.id == Amc.client_id)
                .where(Amc.id == subject_id, Amc.organization_id == organization_id)
            )
        ).first()
        if row is not None:
            owner_id = row[0] or row[1]
            if owner_id == uuid.UUID(int=0):
                owner_id = None
    return RecordOwnerResponse(owner_user_id=owner_id)


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_records(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/amcs/{amc_id}/coverage", response_model=AmcCoverageResponse)
async def internal_check_amc_coverage(
    amc_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    kind: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    on: Optional[date] = Query(None),
    counted_by: Optional[str] = Query(None),
) -> AmcCoverageResponse:
    """Internal coverage check used by Delivery support tickets."""
    return await amc_usage.check_coverage(
        session, organization_id, amc_id, kind=kind, on_date=on, priority=priority, counted_by=counted_by
    )


@router.post("/amcs/{amc_id}/usage", response_model=AmcUsageEntryResponse, status_code=status.HTTP_201_CREATED)
async def internal_record_amc_usage(
    amc_id: uuid.UUID,
    payload: InternalAmcUsageCreate,
    session: DatabaseSession,
    response: Response,
) -> AmcUsageEntryResponse:
    """Idempotently record AMC usage from an external source (e.g. a resolved ticket)."""
    entry, created = await amc_usage.record_internal_usage(session, amc_id, payload)
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.commit()
    return entry
