"""API routes for Marketing / Ads campaigns and daily performance metrics (AD-2)."""

from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    OrgId,
    get_control_client,
    get_delivery_client,
    get_identity_client,
    require_permission,
)
from exceptions import CampaignImportFailedError, RevenueServiceError
from permissions import CAMPAIGN_MANAGE, CAMPAIGN_READ
from schemas.campaign import (
    CampaignCreate,
    CampaignDailyResponse,
    CampaignDailyUpsert,
    CampaignLeadSummary,
    CampaignResponse,
    CampaignSendBack,
    CampaignSummaryResponse,
    CampaignUpdate,
    LegacyLeadMatchApplyRequest,
    LegacyLeadMatchApplyResponse,
    LegacyLeadMatchSuggestion,
    LifetimeSpendResponse,
    MonthlySpendResponse,
    ProjectLifetimeSpend,
)
from schemas.campaign_import import (
    MAX_BATCH_ROWS,
    DailyImportCheckResult,
    DailyImportCreate,
    DailyImportCsvCheckRequest,
    DailyImportFormat,
    DailyImportResponse,
    DailyImportRowsInput,
    DailyImportRowsPage,
    DailyImportRun,
)
from schemas.common import PageResponse
from services import campaign_import, campaign_service
from services.campaign_approvals import CampaignApprovals
from services.control_client import ControlClient
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

CAN_READ = Depends(require_permission(CAMPAIGN_READ))
CAN_MANAGE = Depends(require_permission(CAMPAIGN_MANAGE))
CAN_DECIDE = CAN_READ


def get_campaign_approvals(
    actor: CurrentActor,
    control: ControlClient = Depends(get_control_client),
    identity: IdentityClient = Depends(get_identity_client),
) -> CampaignApprovals:
    return CampaignApprovals(control=control, identity=identity, actor=actor)


CampaignApprovalsDep = Depends(get_campaign_approvals)
DeliveryDep = Depends(get_delivery_client)


async def _sync_recurring_after_commit(
    session: DatabaseSession,
    delivery: DeliveryClient,
    org_id: uuid.UUID,
    campaign: CampaignResponse,
    actor_user_id: uuid.UUID,
) -> CampaignResponse:
    rule_ids = await campaign_service.sync_recurring_tasks_for_campaign(delivery, campaign, actor_user_id)
    if rule_ids is not None and rule_ids != campaign.recurring_rule_ids:
        campaign = await campaign_service.persist_recurring_rule_ids(session, org_id, campaign.id, rule_ids)
        await session.commit()
    return campaign


def _etag(response: Response, campaign: CampaignResponse) -> CampaignResponse:
    response.headers["ETag"] = f'"{campaign.version}"'
    return campaign


@router.get("", response_model=PageResponse[CampaignResponse], dependencies=[CAN_READ])
async def list_campaigns(
    session: DatabaseSession,
    org_id: OrgId,
    platform: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    customer: Optional[uuid.UUID] = Query(None, description="Alias for client_id"),
    for_whom: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    owner_user_id: Optional[uuid.UUID] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[CampaignResponse]:
    """List campaigns with calculated spend, leads, CPL, won leads, revenue, and ROAS."""
    return await campaign_service.list_campaigns(
        session,
        org_id,
        platform=platform,
        client_id=client_id or customer,
        for_whom=for_whom,
        status=status_,
        owner_user_id=owner_user_id,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get("/summary", response_model=CampaignSummaryResponse, dependencies=[CAN_READ])
async def get_campaigns_summary(
    session: DatabaseSession,
    org_id: OrgId,
    platform: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    customer: Optional[uuid.UUID] = Query(None),
    for_whom: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
) -> CampaignSummaryResponse:
    """Totals across filtered campaigns (spend, leads, won, revenue, CPL, ROAS)."""
    return await campaign_service.summary(
        session,
        org_id,
        platform=platform,
        client_id=client_id or customer,
        for_whom=for_whom,
        status=status_,
    )


MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
MAX_LIFETIME_PROJECTS = 200


@router.get("/monthly-spend", response_model=MonthlySpendResponse, dependencies=[CAN_READ])
async def get_monthly_spend(
    session: DatabaseSession,
    org_id: OrgId,
    from_month: str = Query(..., alias="from", pattern=MONTH_PATTERN, description="First month, YYYY-MM"),
    to_month: str = Query(..., alias="to", pattern=MONTH_PATTERN, description="Last month, YYYY-MM"),
    project_id: Optional[list[uuid.UUID]] = Query(None, description="Repeat for several projects"),
    client_id: Optional[uuid.UUID] = Query(None),
) -> MonthlySpendResponse:
    """Ad spend per project per calendar month, split by who paid the platform (customer or us)."""
    return await campaign_service.monthly_spend(
        session, org_id, from_month=from_month, to_month=to_month, project_ids=project_id, client_id=client_id
    )


@router.get("/lifetime-spend", response_model=LifetimeSpendResponse, dependencies=[CAN_READ])
async def get_lifetime_spend(
    session: DatabaseSession,
    org_id: OrgId,
    project_id: list[uuid.UUID] = Query(..., description="Repeat for several projects (at most 200)"),
) -> LifetimeSpendResponse:
    """Ad spend we paid on projects over their whole life, by currency (the project money view). Projects with none are
    left out. The caller's own campaign access applies."""
    wanted = list(dict.fromkeys(project_id))
    if len(wanted) > MAX_LIFETIME_PROJECTS:
        raise RevenueServiceError(422, "TOO_MANY_PROJECTS", f"Ask for at most {MAX_LIFETIME_PROJECTS} projects at a time")
    spend = await campaign_service.lifetime_spend(session, org_id, wanted)
    return LifetimeSpendResponse(data=[
        ProjectLifetimeSpend(project_id=pid, spend_paid_by_agency={cur: float(amount) for cur, amount in by_currency.items()})
        for pid, by_currency in spend.items()
    ])


@router.post("", response_model=CampaignResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_campaign(
    payload: CampaignCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> CampaignResponse:
    """Create a marketing campaign in draft status."""
    campaign = await campaign_service.create_campaign(session, org_id, actor.user_id, payload)
    await session.commit()
    return _etag(response, campaign)


@router.get("/legacy-lead-matches", response_model=list[LegacyLeadMatchSuggestion], dependencies=[CAN_READ])
async def list_legacy_lead_matches(
    session: DatabaseSession,
    org_id: OrgId,
) -> list[LegacyLeadMatchSuggestion]:
    """Preview non-destructive campaign match suggestions for leads with legacy campaign text."""
    return await campaign_service.suggest_legacy_lead_matches(session, org_id)


@router.post(
    "/legacy-lead-matches/apply",
    response_model=LegacyLeadMatchApplyResponse,
    dependencies=[CAN_MANAGE],
)
async def apply_legacy_lead_matches(
    payload: LegacyLeadMatchApplyRequest,
    session: DatabaseSession,
    org_id: OrgId,
) -> LegacyLeadMatchApplyResponse:
    """Confirm and link legacy free-text leads to selected campaigns without erasing company_ref."""
    result = await campaign_service.apply_legacy_lead_matches(session, org_id, payload.mappings)
    await session.commit()
    return result


@router.get("/daily-imports/format", response_model=DailyImportFormat, dependencies=[CAN_READ])
async def get_daily_import_format() -> DailyImportFormat:
    """Supported Google Ads / Meta CSV columns, date formats, and sample template."""
    return campaign_import.FORMAT


@router.post(
    "/daily-imports",
    response_model=DailyImportResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def start_daily_import(
    payload: DailyImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> DailyImportResponse:
    """Start a check-first campaign daily CSV import."""
    job = await campaign_import.start(session, actor, payload)
    await session.commit()
    return await campaign_import.to_response(session, job)


@router.post(
    "/daily-imports/check",
    response_model=DailyImportCheckResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def check_daily_import_csv(
    payload: DailyImportCsvCheckRequest,
    session: DatabaseSession,
    actor: CurrentActor,
) -> DailyImportCheckResult:
    """Parse and check a Google Ads or Meta daily export CSV without writing daily metrics."""
    job, rows = await campaign_import.check_csv(session, actor, payload)
    await session.commit()
    return DailyImportCheckResult(
        campaign_import=await campaign_import.to_response(session, job),
        rows=[campaign_import.row_response(r) for r in rows],
    )


@router.get("/daily-imports", response_model=list[DailyImportResponse], dependencies=[CAN_READ])
async def list_daily_imports(
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
) -> list[DailyImportResponse]:
    jobs = await campaign_import.list_imports(session, org_id, limit=limit)
    return [await campaign_import.to_response(session, job) for job in jobs]


@router.get("/daily-imports/{import_id}", response_model=DailyImportResponse, dependencies=[CAN_READ])
async def get_daily_import(
    import_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> DailyImportResponse:
    job = await campaign_import.get_import(session, org_id, import_id)
    return await campaign_import.to_response(session, job)


@router.post("/daily-imports/{import_id}/rows", response_model=DailyImportCheckResult, dependencies=[CAN_MANAGE])
async def check_daily_import_rows(
    import_id: uuid.UUID,
    payload: DailyImportRowsInput,
    session: DatabaseSession,
    org_id: OrgId,
) -> DailyImportCheckResult:
    job, rows = await campaign_import.check_rows(session, org_id, import_id, payload.rows)
    await session.commit()
    return DailyImportCheckResult(
        campaign_import=await campaign_import.to_response(session, job),
        rows=[campaign_import.row_response(r) for r in rows],
    )


@router.get("/daily-imports/{import_id}/rows", response_model=DailyImportRowsPage, dependencies=[CAN_READ])
async def list_daily_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    problems_only: bool = Query(False),
    after_row: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=MAX_BATCH_ROWS),
) -> DailyImportRowsPage:
    return await campaign_import.list_rows(session, org_id, import_id, problems_only, after_row, limit)


@router.post("/daily-imports/{import_id}/run", response_model=DailyImportResponse, dependencies=[CAN_MANAGE])
async def run_daily_import(
    import_id: uuid.UUID,
    payload: DailyImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
) -> DailyImportResponse:
    """Import every checked daily metric row in one transaction."""
    job = await campaign_import.run(session, actor, import_id, payload.skip_errors)
    await session.commit()
    if job.status == "failed":
        raise CampaignImportFailedError(job.id)
    return await campaign_import.to_response(session, job)


@router.get("/{campaign_id}", response_model=CampaignResponse, dependencies=[CAN_READ])
async def get_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> CampaignResponse:
    """Fetch a single campaign with calculated metrics."""
    return _etag(response, await campaign_service.get_campaign_response(session, org_id, campaign_id))


@router.patch("/{campaign_id}", response_model=CampaignResponse, dependencies=[CAN_MANAGE])
async def update_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: CampaignApprovals = CampaignApprovalsDep,
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    """Edit campaign details; raising budget on a live/paused campaign above the org limit triggers approval."""
    campaign = await campaign_service.update_campaign(
        session, org_id, campaign_id, if_match, payload, actor=actor, approvals=approvals
    )
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.get("/{campaign_id}/daily", response_model=list[CampaignDailyResponse], dependencies=[CAN_READ])
async def list_daily_results(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
) -> list[CampaignDailyResponse]:
    """List daily metrics (spend, impressions, clicks, reported leads, conversions) ordered by date."""
    return await campaign_service.list_daily_results(
        session, org_id, campaign_id, from_date=from_date, to_date=to_date
    )


@router.post("/{campaign_id}/daily", response_model=CampaignDailyResponse, dependencies=[CAN_MANAGE])
async def upsert_daily_result(
    campaign_id: uuid.UUID,
    payload: CampaignDailyUpsert,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> CampaignDailyResponse:
    """Record or update one day's campaign results manually."""
    row = await campaign_service.upsert_daily_result(session, org_id, campaign_id, actor.user_id, payload)
    await session.commit()
    return row


@router.get("/{campaign_id}/leads", response_model=PageResponse[CampaignLeadSummary], dependencies=[CAN_READ])
async def list_campaign_leads(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[CampaignLeadSummary]:
    """List CRM leads attributed to this campaign."""
    return await campaign_service.list_campaign_leads(session, org_id, campaign_id, limit=limit, offset=offset)


@router.post("/{campaign_id}/launch", response_model=CampaignResponse, dependencies=[CAN_MANAGE])
async def launch_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: CampaignApprovals = CampaignApprovalsDep,
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    """Launch a draft campaign directly to live, or send for approval if over the admin budget limit."""
    campaign = await campaign_service.launch_campaign(session, org_id, campaign_id, if_match, actor, approvals)
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.post("/{campaign_id}/approve", response_model=CampaignResponse, dependencies=[CAN_DECIDE])
async def approve_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: CampaignApprovals = CampaignApprovalsDep,
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    """Approve a campaign held for budget approval."""
    campaign = await campaign_service.approve_campaign(session, org_id, campaign_id, if_match, approvals)
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.post("/{campaign_id}/send-back", response_model=CampaignResponse, dependencies=[CAN_DECIDE])
async def send_back_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignSendBack,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: CampaignApprovals = CampaignApprovalsDep,
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    """Send back a pending campaign launch or budget increase with a reason."""
    campaign = await campaign_service.send_back_campaign(
        session, org_id, campaign_id, if_match, payload.reason, approvals
    )
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.post("/{campaign_id}/pause", response_model=CampaignResponse, dependencies=[CAN_MANAGE])
async def pause_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    campaign = await campaign_service.transition_campaign_status(session, org_id, campaign_id, if_match, "paused")
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.post("/{campaign_id}/resume", response_model=CampaignResponse, dependencies=[CAN_MANAGE])
async def resume_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    approvals: CampaignApprovals = CampaignApprovalsDep,
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    campaign = await campaign_service.transition_campaign_status(
        session, org_id, campaign_id, if_match, "live", actor=actor, approvals=approvals
    )
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)


@router.post("/{campaign_id}/end", response_model=CampaignResponse, dependencies=[CAN_MANAGE])
async def end_campaign(
    campaign_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    delivery: DeliveryClient = DeliveryDep,
) -> CampaignResponse:
    campaign = await campaign_service.transition_campaign_status(session, org_id, campaign_id, if_match, "ended")
    await session.commit()
    campaign = await _sync_recurring_after_commit(session, delivery, org_id, campaign, actor.user_id)
    return _etag(response, campaign)
