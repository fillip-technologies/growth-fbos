"""Marketing / Ads campaigns CRUD, daily results, and CRM ROI calculations (AD-2)."""

from collections import defaultdict
import calendar
from datetime import date, datetime, time, timezone
from decimal import Decimal
import logging
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ApprovalsUnavailableError,
    CampaignNotFoundError,
    ClientNotFoundError,
    DeliveryServiceUnavailableError,
    DuplicateCodeError,
    InvalidStateTransitionError,
    PreconditionRequiredError,
    RevenueServiceError,
    SendBackReasonRequiredError,
    VersionConflictError,
)
from services import campaign_approvals
from services.campaign_approvals import CampaignApprovals
from services.delivery_client import DeliveryClient
from services.identity_client import Actor
from models.campaign import AdCampaign, AdCampaignDaily
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from models.quotation import Quotation
from schemas.campaign import (
    CampaignCreate,
    CampaignDailyResponse,
    CampaignDailyUpsert,
    CampaignLeadSummary,
    CampaignResponse,
    CampaignSummaryResponse,
    CampaignTotals,
    CampaignUpdate,
    LegacyLeadMatchApplyResponse,
    LegacyLeadMatchMapping,
    LegacyLeadMatchSuggestion,
    MonthlySpend,
    MonthlySpendCampaign,
    MonthlySpendResponse,
)
from schemas.common import PageMeta, PageResponse

ALLOWED_CHECKLIST_ITEMS = (
    "daily_spend_check",
    "weekly_optimisation",
    "weekly_client_report",
    "monthly_billing",
)

CHECKLIST_TASK_SPECS: dict[str, tuple[str, str, int]] = {
    "daily_spend_check": ("Daily spend check: {name}", "FREQ=DAILY;INTERVAL=1", 0),
    "weekly_optimisation": ("Weekly optimisation: {name}", "FREQ=WEEKLY;INTERVAL=1", 1),
    "weekly_client_report": ("Weekly client report: {name}", "FREQ=WEEKLY;INTERVAL=1", 1),
    "monthly_billing": ("Monthly billing check: {name}", "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=1", 2),
}

logger = logging.getLogger("revenue.campaigns")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None or not if_match.strip():
        raise PreconditionRequiredError()
    cleaned = if_match.strip().strip('"')
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip('"')
    try:
        expected = int(cleaned)
    except ValueError as exc:
        raise VersionConflictError(current_version) from exc
    if expected != current_version:
        raise VersionConflictError(current_version)


async def _next_campaign_no(session: AsyncSession, org_id: uuid.UUID) -> str:
    year = _now().year
    prefix = f"CMP-{year}-"
    existing = set(
        (
            await session.execute(
                select(AdCampaign.campaign_no).where(
                    AdCampaign.organization_id == org_id,
                    AdCampaign.campaign_no.like(f"{prefix}%"),
                )
            )
        ).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


async def get_campaign(session: AsyncSession, org_id: uuid.UUID, campaign_id: uuid.UUID) -> AdCampaign:
    campaign = (
        await session.execute(
            select(AdCampaign).where(AdCampaign.id == campaign_id, AdCampaign.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if campaign is None:
        raise CampaignNotFoundError(str(campaign_id))
    return campaign


async def _validate_links(
    session: AsyncSession,
    org_id: uuid.UUID,
    client_id: Optional[uuid.UUID],
    client_service_id: Optional[uuid.UUID],
) -> None:
    if client_id is not None:
        cid = (
            await session.execute(
                select(Client.id).where(Client.id == client_id, Client.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if cid is None:
            raise ClientNotFoundError(str(client_id))


async def _totals_for_campaigns(
    session: AsyncSession, org_id: uuid.UUID, campaign_ids: list[uuid.UUID]
) -> dict[uuid.UUID, CampaignTotals]:
    if not campaign_ids:
        return {}

    totals: dict[uuid.UUID, dict] = {
        cid: {
            "spend": 0.0,
            "impressions": 0,
            "clicks": 0,
            "leads_reported": 0,
            "conversions": 0,
            "leads": 0,
            "won_leads": 0,
            "revenue": 0.0,
        }
        for cid in campaign_ids
    }

    # 1. Aggregate daily spend/impressions/clicks/leads_reported/conversions
    daily_rows = (
        await session.execute(
            select(
                AdCampaignDaily.campaign_id,
                func.coalesce(func.sum(AdCampaignDaily.spend), 0),
                func.coalesce(func.sum(AdCampaignDaily.impressions), 0),
                func.coalesce(func.sum(AdCampaignDaily.clicks), 0),
                func.coalesce(func.sum(AdCampaignDaily.leads_reported), 0),
                func.coalesce(func.sum(AdCampaignDaily.conversions), 0),
            )
            .where(
                AdCampaignDaily.organization_id == org_id,
                AdCampaignDaily.campaign_id.in_(campaign_ids),
            )
            .group_by(AdCampaignDaily.campaign_id)
        )
    ).all()
    for cid, spend, imp, clicks, rep, conv in daily_rows:
        totals[cid]["spend"] = round(float(spend or 0), 2)
        totals[cid]["impressions"] = int(imp or 0)
        totals[cid]["clicks"] = int(clicks or 0)
        totals[cid]["leads_reported"] = int(rep or 0)
        totals[cid]["conversions"] = int(conv or 0)

    # 2. Aggregate linked CRM leads and track conversion/won opportunities -> revenue
    lead_rows = (
        await session.execute(
            select(Lead.id, Lead.campaign_id, Lead.status).where(
                Lead.organization_id == org_id,
                Lead.campaign_id.in_(campaign_ids),
            )
        )
    ).all()
    lead_to_campaign: dict[uuid.UUID, uuid.UUID] = {}
    won_lead_ids: set[uuid.UUID] = set()
    for lid, cid, l_status in lead_rows:
        if cid is None:
            continue
        totals[cid]["leads"] += 1
        lead_to_campaign[lid] = cid
        if l_status == "converted":
            won_lead_ids.add(lid)

    if lead_to_campaign:
        opp_rows = (
            await session.execute(
                select(
                    Opportunity.id,
                    Opportunity.lead_id,
                    Opportunity.status,
                    Opportunity.expected_value,
                ).where(
                    Opportunity.organization_id == org_id,
                    Opportunity.lead_id.in_(list(lead_to_campaign)),
                )
            )
        ).all()
        won_opp_to_lead: dict[uuid.UUID, uuid.UUID] = {}
        won_opp_fallback_value: dict[uuid.UUID, float] = {}
        for oid, lid, o_status, exp_val in opp_rows:
            if o_status == "won" and lid in lead_to_campaign:
                won_lead_ids.add(lid)
                won_opp_to_lead[oid] = lid
                won_opp_fallback_value[oid] = float(exp_val or 0)

        for lid in won_lead_ids:
            totals[lead_to_campaign[lid]]["won_leads"] += 1

        if won_opp_to_lead:
            opp_ids = list(won_opp_to_lead)
            contract_sums: dict[uuid.UUID, float] = defaultdict(float)
            c_rows = (
                await session.execute(
                    select(Contract.opportunity_id, func.coalesce(func.sum(Contract.total_value), 0))
                    .where(
                        Contract.organization_id == org_id,
                        Contract.opportunity_id.in_(opp_ids),
                        Contract.status.not_in(["cancelled", "terminated"]),
                    )
                    .group_by(Contract.opportunity_id)
                )
            ).all()
            for oid, total_v in c_rows:
                contract_sums[oid] = float(total_v or 0)

            quote_sums: dict[uuid.UUID, float] = defaultdict(float)
            q_rows = (
                await session.execute(
                    select(Quotation.opportunity_id, func.coalesce(func.sum(Quotation.grand_total), 0))
                    .join(Client, Client.id == Quotation.client_id)
                    .where(
                        Client.organization_id == org_id,
                        Quotation.opportunity_id.in_(opp_ids),
                        Quotation.status == "accepted",
                    )
                    .group_by(Quotation.opportunity_id)
                )
            ).all()
            for oid, q_total in q_rows:
                quote_sums[oid] = float(q_total or 0)

            for oid, lid in won_opp_to_lead.items():
                rev = contract_sums.get(oid) or quote_sums.get(oid) or won_opp_fallback_value.get(oid, 0.0)
                totals[lead_to_campaign[lid]]["revenue"] += rev

    result: dict[uuid.UUID, CampaignTotals] = {}
    for cid, d in totals.items():
        spend = round(d["spend"], 2)
        leads_cnt = d["leads"]
        revenue = round(d["revenue"], 2)
        cpl = round(spend / leads_cnt, 2) if leads_cnt > 0 and spend > 0 else (0.0 if leads_cnt > 0 else None)
        roas = round(revenue / spend, 2) if spend > 0 else None
        result[cid] = CampaignTotals(
            spend=spend,
            impressions=d["impressions"],
            clicks=d["clicks"],
            leads_reported=d["leads_reported"],
            conversions=d["conversions"],
            leads=leads_cnt,
            won_leads=d["won_leads"],
            revenue=revenue,
            cost_per_lead=cpl,
            roas=roas,
        )
    return result


async def _to_responses(session: AsyncSession, org_id: uuid.UUID, rows: list[AdCampaign]) -> list[CampaignResponse]:
    if not rows:
        return []
    totals_map = await _totals_for_campaigns(session, org_id, [r.id for r in rows])
    client_ids = {r.client_id for r in rows if r.client_id is not None}
    client_names: dict[uuid.UUID, str] = {}
    if client_ids:
        for cid, cname in (
            await session.execute(select(Client.id, Client.name).where(Client.id.in_(client_ids)))
        ).all():
            client_names[cid] = cname

    out: list[CampaignResponse] = []
    for r in rows:
        out.append(
            CampaignResponse(
                id=r.id,
                organization_id=r.organization_id,
                campaign_no=r.campaign_no,
                name=r.name,
                platform=r.platform,  # type: ignore[arg-type]
                objective=r.objective,  # type: ignore[arg-type]
                for_whom=r.for_whom,  # type: ignore[arg-type]
                client_id=r.client_id,
                client_name=client_names.get(r.client_id) if r.client_id else None,
                project_id=r.project_id,
                client_service_id=r.client_service_id,
                spend_paid_by=r.spend_paid_by,  # type: ignore[arg-type]
                ad_account_id=r.ad_account_id,
                budget_type=r.budget_type,  # type: ignore[arg-type]
                budget_amount=float(r.budget_amount),
                approved_budget_amount=float(r.approved_budget_amount) if r.approved_budget_amount is not None else None,
                currency=r.currency,
                start_date=r.start_date,
                end_date=r.end_date,
                status=r.status,  # type: ignore[arg-type]
                owner_user_id=r.owner_user_id,
                team_unit_id=r.team_unit_id,
                landing_page_url=r.landing_page_url,
                utm_campaign=r.utm_campaign,
                checklist=list(r.checklist or []),
                recurring_rule_ids=list(r.recurring_rule_ids or []),
                approval_request_id=r.approval_request_id,
                pending_budget_amount=(
                    float(r.pending_budget_amount) if r.pending_budget_amount is not None else None
                ),
                notes=r.notes,
                version=r.version,
                created_at=r.created_at,
                updated_at=r.updated_at,
                totals=totals_map.get(r.id, CampaignTotals()),
            )
        )
    return out


async def get_campaign_response(session: AsyncSession, org_id: uuid.UUID, campaign_id: uuid.UUID) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    return (await _to_responses(session, org_id, [row]))[0]


async def list_campaigns(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    platform: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    for_whom: Optional[str] = None,
    status: Optional[str] = None,
    owner_user_id: Optional[uuid.UUID] = None,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[CampaignResponse]:
    query = select(AdCampaign).where(AdCampaign.organization_id == org_id)
    if platform:
        query = query.where(AdCampaign.platform == platform)
    if client_id is not None:
        query = query.where(AdCampaign.client_id == client_id)
    if for_whom:
        query = query.where(AdCampaign.for_whom == for_whom)
    if status:
        query = query.where(AdCampaign.status == status)
    if owner_user_id is not None:
        query = query.where(AdCampaign.owner_user_id == owner_user_id)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(
            or_(
                AdCampaign.name.ilike(pat),
                AdCampaign.campaign_no.ilike(pat),
                AdCampaign.utm_campaign.ilike(pat),
                AdCampaign.ad_account_id.ilike(pat),
            )
        )

    rows = list(
        (
            await session.execute(
                query.order_by(AdCampaign.created_at.desc(), AdCampaign.id.desc()).offset(offset).limit(limit + 1)
            )
        ).scalars().all()
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    return PageResponse(
        data=await _to_responses(session, org_id, page_rows),
        page=PageMeta(
            next_cursor=str(offset + limit) if has_more else None,
            has_more=has_more,
            limit=limit,
        ),
    )


async def summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    platform: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    for_whom: Optional[str] = None,
    status: Optional[str] = None,
) -> CampaignSummaryResponse:
    query = select(AdCampaign).where(AdCampaign.organization_id == org_id)
    if platform:
        query = query.where(AdCampaign.platform == platform)
    if client_id is not None:
        query = query.where(AdCampaign.client_id == client_id)
    if for_whom:
        query = query.where(AdCampaign.for_whom == for_whom)
    if status:
        query = query.where(AdCampaign.status == status)

    rows = list((await session.execute(query)).scalars().all())
    totals_map = await _totals_for_campaigns(session, org_id, [r.id for r in rows])

    total_spend = round(sum(t.spend for t in totals_map.values()), 2)
    total_leads = sum(t.leads for t in totals_map.values())
    won_leads = sum(t.won_leads for t in totals_map.values())
    total_revenue = round(sum(t.revenue for t in totals_map.values()), 2)
    cpl = round(total_spend / total_leads, 2) if total_leads > 0 and total_spend > 0 else (0.0 if total_leads > 0 else None)
    roas = round(total_revenue / total_spend, 2) if total_spend > 0 else None
    return CampaignSummaryResponse(
        campaign_count=len(rows),
        live_count=sum(1 for r in rows if r.status == "live"),
        total_spend=total_spend,
        total_leads=total_leads,
        won_leads=won_leads,
        total_revenue=total_revenue,
        cost_per_lead=cpl,
        roas=roas,
    )


async def create_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    data: CampaignCreate,
) -> CampaignResponse:
    await _validate_links(session, org_id, data.client_id, data.client_service_id)

    campaign_no = data.campaign_no.strip() if data.campaign_no else await _next_campaign_no(session, org_id)
    dup = (
        await session.execute(
            select(AdCampaign.id).where(
                AdCampaign.organization_id == org_id,
                AdCampaign.campaign_no == campaign_no,
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise DuplicateCodeError("campaign_no", campaign_no)

    row = AdCampaign(
        organization_id=org_id,
        campaign_no=campaign_no,
        name=data.name.strip(),
        platform=data.platform,
        objective=data.objective,
        for_whom=data.for_whom,
        client_id=data.client_id,
        project_id=data.project_id,
        client_service_id=data.client_service_id,
        spend_paid_by=data.spend_paid_by,
        ad_account_id=data.ad_account_id.strip() if data.ad_account_id else None,
        budget_type=data.budget_type,
        budget_amount=Decimal(str(data.budget_amount)),
        currency=data.currency.upper(),
        start_date=data.start_date,
        end_date=data.end_date,
        status="draft",
        owner_user_id=data.owner_user_id or actor_user_id,
        team_unit_id=data.team_unit_id,
        landing_page_url=data.landing_page_url.strip() if data.landing_page_url else None,
        utm_campaign=data.utm_campaign.strip() if data.utm_campaign else None,
        checklist=[c.strip() for c in data.checklist if c and c.strip()],
        notes=data.notes,
        version=1,
        created_by_user_id=actor_user_id,
    )
    session.add(row)
    await session.flush()
    # created_at/updated_at come from server_default. MariaDB (live) hands them back via
    # INSERT..RETURNING; MySQL has no RETURNING, so load them here instead of lazily (an
    # implicit lazy load fails under asyncio with MissingGreenlet).
    await session.refresh(row, attribute_names=["created_at", "updated_at"])
    return (await _to_responses(session, org_id, [row]))[0]


async def update_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    data: CampaignUpdate,
    *,
    actor: Optional[Actor] = None,
    approvals: Optional[CampaignApprovals] = None,
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    _check_if_match(if_match, row.version)

    client_id = data.client_id if "client_id" in data.model_fields_set else row.client_id
    service_id = data.client_service_id if "client_service_id" in data.model_fields_set else row.client_service_id
    await _validate_links(session, org_id, client_id, service_id)

    start_date = data.start_date if "start_date" in data.model_fields_set else row.start_date
    end_date = data.end_date if "end_date" in data.model_fields_set else row.end_date
    if start_date and end_date and end_date < start_date:
        raise RevenueServiceError(422, "VALIDATION_ERROR", "end_date must be on or after start_date")

    budget_needs_approval = False
    raised_request_id: Optional[uuid.UUID] = None
    if "budget_amount" in data.model_fields_set and data.budget_amount is not None and row.status in ("live", "paused"):
        old_budget = float(row.budget_amount)
        new_budget = float(data.budget_amount)
        approved_cap = float(row.approved_budget_amount) if row.approved_budget_amount is not None else None
        limit = await campaign_approvals.approval_limit(session, org_id)
        if new_budget > old_budget and campaign_approvals.needs_approval(new_budget, limit, approved_cap):
            if approvals is None:
                raise ApprovalsUnavailableError()
            budget_needs_approval = True
            expected_version = row.version
            target_unit_id = data.team_unit_id if "team_unit_id" in data.model_fields_set else row.team_unit_id
            target_owner_id = data.owner_user_id if "owner_user_id" in data.model_fields_set else row.owner_user_id
            submitter_id = actor.user_id if actor else approvals.actor.user_id
            campaign_snapshot = campaign_approvals.snapshot(row)
            # Close read snapshot before calling Identity/Control over HTTP.
            await session.rollback()
            assert limit is not None
            unit_id = await campaign_approvals.prefetch_unit_id(
                approvals.identity, org_id, target_unit_id, target_owner_id
            )
            raised_request_id = await campaign_approvals.raise_request(
                approvals,
                campaign_snapshot,
                target_budget=new_budget,
                limit_amount=limit,
                unit_id=unit_id,
                submitter_id=submitter_id,
                subject_version=expected_version + 1,
            )
            row = await get_campaign(session, org_id, campaign_id)
            if row.version != expected_version:
                raise VersionConflictError(row.version)

    if data.name is not None:
        row.name = data.name.strip()
    if data.platform is not None:
        row.platform = data.platform
    if data.objective is not None:
        row.objective = data.objective
    if data.for_whom is not None:
        row.for_whom = data.for_whom
    if "client_id" in data.model_fields_set:
        row.client_id = data.client_id
        if data.client_id is not None:
            row.for_whom = "customer"
    if row.for_whom == "customer" and row.client_id is None:
        raise RevenueServiceError(422, "VALIDATION_ERROR", "client_id is required when for_whom is 'customer'")
    if data.spend_paid_by is not None:
        row.spend_paid_by = data.spend_paid_by
    if row.for_whom == "company":
        row.spend_paid_by = "agency"
    if "project_id" in data.model_fields_set:
        row.project_id = data.project_id
    if "client_service_id" in data.model_fields_set:
        row.client_service_id = data.client_service_id
    if "ad_account_id" in data.model_fields_set:
        row.ad_account_id = data.ad_account_id.strip() if data.ad_account_id else None
    if data.budget_type is not None:
        row.budget_type = data.budget_type
    if data.budget_amount is not None:
        row.budget_amount = Decimal(str(data.budget_amount))
    if data.currency is not None:
        row.currency = data.currency.upper()
    if "start_date" in data.model_fields_set:
        row.start_date = data.start_date
    if "end_date" in data.model_fields_set:
        row.end_date = data.end_date
    if "owner_user_id" in data.model_fields_set:
        row.owner_user_id = data.owner_user_id
    if "team_unit_id" in data.model_fields_set:
        row.team_unit_id = data.team_unit_id
    if "landing_page_url" in data.model_fields_set:
        row.landing_page_url = data.landing_page_url.strip() if data.landing_page_url else None
    if "utm_campaign" in data.model_fields_set:
        row.utm_campaign = data.utm_campaign.strip() if data.utm_campaign else None
    if data.checklist is not None:
        row.checklist = [c.strip() for c in data.checklist if c and c.strip()]
    if "notes" in data.model_fields_set:
        row.notes = data.notes
    if budget_needs_approval:
        row.status = "pending_approval"
        row.pending_budget_amount = Decimal(str(data.budget_amount))
        row.approval_request_id = raised_request_id

    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


MAX_SPEND_MONTHS = 24


def parse_month(value: str) -> date:
    try:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1)
    except ValueError as exc:
        raise RevenueServiceError(422, "MONTH_INVALID", f"'{value}' is not a month (YYYY-MM)") from exc


def month_end(first: date) -> date:
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


async def monthly_spend(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    from_month: str,
    to_month: str,
    project_ids: Optional[list[uuid.UUID]] = None,
    client_id: Optional[uuid.UUID] = None,
) -> MonthlySpendResponse:
    """Ad spend per project per calendar month (the same months as an ongoing project's periods),
    split by who paid the platform."""
    start = parse_month(from_month)
    end = month_end(parse_month(to_month))
    month_count = (end.year - start.year) * 12 + end.month - start.month + 1
    if month_count < 1:
        raise RevenueServiceError(422, "MONTH_RANGE_INVALID", "'to' must be the same month as 'from' or later")
    if month_count > MAX_SPEND_MONTHS:
        raise RevenueServiceError(
            422, "MONTH_RANGE_INVALID", f"At most {MAX_SPEND_MONTHS} months can be asked for at once"
        )

    query = (
        select(AdCampaign, AdCampaignDaily.metric_date, AdCampaignDaily.spend)
        .join(AdCampaignDaily, AdCampaignDaily.campaign_id == AdCampaign.id)
        .where(
            AdCampaign.organization_id == org_id,
            AdCampaignDaily.organization_id == org_id,
            AdCampaignDaily.metric_date >= start,
            AdCampaignDaily.metric_date <= end,
        )
    )
    if project_ids:
        query = query.where(AdCampaign.project_id.in_(project_ids))
    if client_id is not None:
        query = query.where(AdCampaign.client_id == client_id)

    groups: dict[tuple, dict] = {}
    for campaign, metric_date, spend in (await session.execute(query)).all():
        amount = Decimal(spend or 0)
        first = metric_date.replace(day=1)
        key = (first, campaign.project_id, campaign.client_id, campaign.currency)
        group = groups.setdefault(key, {"client": Decimal("0"), "agency": Decimal("0"), "campaigns": {}})
        paid_by = "agency" if campaign.spend_paid_by == "agency" else "client"
        group[paid_by] += amount
        entry = group["campaigns"].setdefault(campaign.id, [campaign, Decimal("0")])
        entry[1] += amount

    months: list[MonthlySpend] = []
    for (first, project_id, cid, currency), group in sorted(
        groups.items(), key=lambda item: (item[0][0], str(item[0][1] or ""), str(item[0][2] or ""), item[0][3])
    ):
        campaigns = sorted(group["campaigns"].values(), key=lambda entry: entry[0].campaign_no)
        months.append(
            MonthlySpend(
                month=first.strftime("%Y-%m"),
                period_start=first,
                period_end=month_end(first),
                project_id=project_id,
                client_id=cid,
                currency=currency,
                spend=float(group["client"] + group["agency"]),
                spend_paid_by_client=float(group["client"]),
                spend_paid_by_agency=float(group["agency"]),
                campaigns=[
                    MonthlySpendCampaign(
                        campaign_id=c.id,
                        campaign_no=c.campaign_no,
                        name=c.name,
                        platform=c.platform,  # type: ignore[arg-type]
                        spend_paid_by=c.spend_paid_by,  # type: ignore[arg-type]
                        spend=float(total),
                    )
                    for c, total in campaigns
                ],
            )
        )
    return MonthlySpendResponse(from_month=start.strftime("%Y-%m"), to_month=end.strftime("%Y-%m"), months=months)


async def lifetime_spend(
    session: AsyncSession, org_id: uuid.UUID, project_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Decimal]]:
    """Ad spend we (the agency) paid on each project's campaigns over their whole life, by currency. One query
    for any number of projects; spend the customer paid is not our cost and is left out."""
    if not project_ids:
        return {}
    rows = await session.execute(
        select(AdCampaign.project_id, AdCampaign.currency, func.coalesce(func.sum(AdCampaignDaily.spend), 0))
        .join(AdCampaignDaily, AdCampaignDaily.campaign_id == AdCampaign.id)
        .where(
            AdCampaign.organization_id == org_id,
            AdCampaignDaily.organization_id == org_id,
            AdCampaign.project_id.in_(project_ids),
            AdCampaign.spend_paid_by == "agency",
        )
        .group_by(AdCampaign.project_id, AdCampaign.currency)
    )
    spend: dict[uuid.UUID, dict[str, Decimal]] = {}
    for project_id, currency, total in rows.all():
        spend.setdefault(project_id, {})[str(currency).upper()] = Decimal(str(total or 0))
    return spend


async def spend_between(
    session: AsyncSession,
    org_id: uuid.UUID,
    project_ids: list[uuid.UUID],
    start: date,
    end: date,
    currency: str,
) -> tuple[Decimal, Decimal]:
    """Ad spend on these projects' campaigns from `start` to `end` in `currency`: (paid by the
    customer, paid by us). Campaigns in another currency are not counted."""
    if not project_ids:
        return Decimal("0"), Decimal("0")
    rows = await session.execute(
        select(AdCampaign.spend_paid_by, func.coalesce(func.sum(AdCampaignDaily.spend), 0))
        .join(AdCampaignDaily, AdCampaignDaily.campaign_id == AdCampaign.id)
        .where(
            AdCampaign.organization_id == org_id,
            AdCampaign.project_id.in_(project_ids),
            AdCampaign.currency == currency.upper(),
            AdCampaignDaily.metric_date >= start,
            AdCampaignDaily.metric_date <= end,
        )
        .group_by(AdCampaign.spend_paid_by)
    )
    paid = {paid_by: Decimal(str(total or 0)) for paid_by, total in rows.all()}
    return paid.get("client", Decimal("0")), paid.get("agency", Decimal("0"))


async def list_daily_results(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> list[CampaignDailyResponse]:
    await get_campaign(session, org_id, campaign_id)
    query = select(AdCampaignDaily).where(
        AdCampaignDaily.organization_id == org_id,
        AdCampaignDaily.campaign_id == campaign_id,
    )
    if from_date is not None:
        query = query.where(AdCampaignDaily.metric_date >= from_date)
    if to_date is not None:
        query = query.where(AdCampaignDaily.metric_date <= to_date)
    rows = (await session.execute(query.order_by(AdCampaignDaily.metric_date.asc()))).scalars().all()
    return [
        CampaignDailyResponse(
            id=r.id,
            campaign_id=r.campaign_id,
            metric_date=r.metric_date,
            spend=float(r.spend),
            impressions=r.impressions,
            clicks=r.clicks,
            leads_reported=r.leads_reported,
            conversions=r.conversions,
            source=r.source,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


async def upsert_daily_result(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    data: CampaignDailyUpsert,
    *,
    source: str = "manual",
) -> CampaignDailyResponse:
    await get_campaign(session, org_id, campaign_id)
    existing = (
        await session.execute(
            select(AdCampaignDaily).where(
                AdCampaignDaily.organization_id == org_id,
                AdCampaignDaily.campaign_id == campaign_id,
                AdCampaignDaily.metric_date == data.metric_date,
            )
        )
    ).scalar_one_or_none()
    now = _now()
    if existing is None:
        existing = AdCampaignDaily(
            organization_id=org_id,
            campaign_id=campaign_id,
            metric_date=data.metric_date,
            spend=Decimal(str(data.spend)),
            impressions=data.impressions,
            clicks=data.clicks,
            leads_reported=data.leads_reported,
            conversions=data.conversions,
            source=source,
            created_by_user_id=actor_user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(existing)
    else:
        existing.spend = Decimal(str(data.spend))
        existing.impressions = data.impressions
        existing.clicks = data.clicks
        existing.leads_reported = data.leads_reported
        existing.conversions = data.conversions
        existing.source = source
        existing.updated_at = now
    await session.flush()
    return CampaignDailyResponse(
        id=existing.id,
        campaign_id=existing.campaign_id,
        metric_date=existing.metric_date,
        spend=float(existing.spend),
        impressions=existing.impressions,
        clicks=existing.clicks,
        leads_reported=existing.leads_reported,
        conversions=existing.conversions,
        source=existing.source,
        created_at=existing.created_at,
        updated_at=existing.updated_at,
    )


async def list_campaign_leads(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    limit: int = 50,
    offset: int = 0,
) -> PageResponse[CampaignLeadSummary]:
    await get_campaign(session, org_id, campaign_id)
    rows = list(
        (
            await session.execute(
                select(Lead)
                .where(Lead.organization_id == org_id, Lead.campaign_id == campaign_id)
                .order_by(Lead.created_at.desc(), Lead.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        ).scalars().all()
    )
    has_more = len(rows) > limit
    items = [
        CampaignLeadSummary(
            id=r.id,
            code=r.name if r.name.startswith("LD-") else f"LD-{str(r.id)[:8].upper()}",
            contact_name=r.contact_name,
            contact_email=r.contact_email,
            company_name=r.company_name,
            source=r.source,
            campaign_ref=r.company_ref,
            status=r.status,
            owner_user_id=r.owner_user_id,
            created_at=r.created_at,
        )
        for r in rows[:limit]
    ]
    return PageResponse(
        data=items,
        page=PageMeta(
            next_cursor=str(offset + limit) if has_more else None,
            has_more=has_more,
            limit=limit,
        ),
    )


async def transition_campaign_status(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    to_status: str,
    *,
    actor: Optional[Actor] = None,
    approvals: Optional[CampaignApprovals] = None,
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    _check_if_match(if_match, row.version)

    allowed = {
        "draft": {"live", "paused", "ended"},
        "pending_approval": {"live", "draft", "ended"},
        "live": {"paused", "ended"},
        "paused": {"live", "ended"},
        "ended": set(),
    }.get(row.status, set())
    if to_status not in allowed:
        raise InvalidStateTransitionError(row.status, to_status)

    if to_status == "live" and row.status == "paused":
        limit = await campaign_approvals.approval_limit(session, org_id)
        approved_cap = float(row.approved_budget_amount) if row.approved_budget_amount is not None else None
        budget_val = float(row.budget_amount)
        if campaign_approvals.needs_approval(budget_val, limit, approved_cap):
            if approvals is None:
                raise ApprovalsUnavailableError()
            expected_version = row.version
            snapshot = campaign_approvals.snapshot(row)
            target_unit_id = row.team_unit_id
            submitter_id = actor.user_id if actor else approvals.actor.user_id
            await session.rollback()
            assert limit is not None
            unit_id = await campaign_approvals.prefetch_unit_id(
                approvals.identity, org_id, target_unit_id, snapshot.owner_user_id
            )
            req_id = await campaign_approvals.raise_request(
                approvals,
                snapshot,
                target_budget=budget_val,
                limit_amount=limit,
                unit_id=unit_id,
                submitter_id=submitter_id,
                subject_version=expected_version + 1,
            )
            row = await get_campaign(session, org_id, campaign_id)
            if row.version != expected_version:
                raise VersionConflictError(row.version)
            row.status = "pending_approval"
            row.pending_budget_amount = row.budget_amount
            row.approval_request_id = req_id
            row.updated_at = _now()
            row.version += 1
            await session.flush()
            return (await _to_responses(session, org_id, [row]))[0]

    row.status = to_status
    if to_status == "live" and row.approved_budget_amount is None:
        row.approved_budget_amount = row.budget_amount
    if to_status in ("live", "ended"):
        row.pending_budget_amount = None
    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


async def launch_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    actor: Actor,
    approvals: Optional[CampaignApprovals],
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    _check_if_match(if_match, row.version)
    if row.status != "draft":
        raise InvalidStateTransitionError(row.status, "launch")

    budget_val = float(row.budget_amount)
    limit = await campaign_approvals.approval_limit(session, org_id)
    if campaign_approvals.needs_approval(budget_val, limit):
        if approvals is None:
            raise ApprovalsUnavailableError()
        expected_version = row.version
        snapshot = campaign_approvals.snapshot(row)
        target_unit_id = row.team_unit_id
        await session.rollback()
        assert limit is not None
        unit_id = await campaign_approvals.prefetch_unit_id(
            approvals.identity, org_id, target_unit_id, snapshot.owner_user_id
        )
        req_id = await campaign_approvals.raise_request(
            approvals,
            snapshot,
            target_budget=budget_val,
            limit_amount=limit,
            unit_id=unit_id,
            submitter_id=actor.user_id,
            subject_version=expected_version + 1,
        )
        row = await get_campaign(session, org_id, campaign_id)
        if row.version != expected_version:
            raise VersionConflictError(row.version)
        row.status = "pending_approval"
        row.pending_budget_amount = row.budget_amount
        row.approval_request_id = req_id
    else:
        row.status = "live"
        row.approved_budget_amount = row.budget_amount
        row.pending_budget_amount = None

    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


async def approve_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    approvals: Optional[CampaignApprovals],
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    _check_if_match(if_match, row.version)
    if row.status != "pending_approval":
        raise InvalidStateTransitionError(row.status, "approve")
    if approvals is None:
        raise ApprovalsUnavailableError()
    if row.approval_request_id is None:
        raise RevenueServiceError(409, "NO_APPROVAL_REQUEST", "No pending approval request on this campaign")

    expected_version = row.version
    req_id = row.approval_request_id
    await session.rollback()

    outcome = await campaign_approvals.decide(
        approvals, req_id, decision="approve", subject_version=expected_version
    )
    row = await get_campaign(session, org_id, campaign_id)
    if row.version != expected_version:
        raise VersionConflictError(row.version)

    if outcome.request_completed and outcome.request.status == "approved":
        row.status = "live"
        row.approved_budget_amount = row.pending_budget_amount or row.budget_amount
        row.pending_budget_amount = None
        row.updated_at = _now()
        row.version += 1
        await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


async def send_back_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    reason: str,
    approvals: Optional[CampaignApprovals],
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    _check_if_match(if_match, row.version)
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise SendBackReasonRequiredError()
    if row.status != "pending_approval":
        raise InvalidStateTransitionError(row.status, "send_back")
    if approvals is None:
        raise ApprovalsUnavailableError()
    if row.approval_request_id is None:
        raise RevenueServiceError(409, "NO_APPROVAL_REQUEST", "No pending approval request on this campaign")

    expected_version = row.version
    req_id = row.approval_request_id
    await session.rollback()

    await campaign_approvals.decide(
        approvals,
        req_id,
        decision="request_revision",
        subject_version=expected_version,
        comment=cleaned_reason,
    )
    row = await get_campaign(session, org_id, campaign_id)
    if row.version != expected_version:
        raise VersionConflictError(row.version)

    if row.approved_budget_amount is not None:
        # Returning a budget-increase request restores the live campaign at its previously approved budget.
        row.budget_amount = row.approved_budget_amount
        row.status = "live"
    else:
        row.status = "draft"
    row.pending_budget_amount = None
    row.approval_request_id = None
    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


async def sync_recurring_tasks_for_campaign(
    delivery: Optional[DeliveryClient],
    campaign: CampaignResponse,
    actor_user_id: uuid.UUID,
) -> Optional[list[str]]:
    """
    Sync W2 repeating tasks in Delivery for `campaign.checklist` while `live`, pause when
    `paused`/`pending_approval`, and end when `ended`. Must be called OUTSIDE any DB transaction.
    """
    if delivery is None:
        return None
    if campaign.status != "live" and not campaign.recurring_rule_ids:
        return None
    if not campaign.checklist and not campaign.recurring_rule_ids:
        return None

    target_status = {
        "live": "active",
        "ended": "ended",
    }.get(campaign.status, "paused")

    items = []
    for code in campaign.checklist:
        spec = CHECKLIST_TASK_SPECS.get(code)
        if spec:
            tmpl, rrule_str, due_days = spec
            title = tmpl.format(name=campaign.name)
        else:
            title = f"{code.replace('_', ' ').title()}: {campaign.name}"
            rrule_str, due_days = "FREQ=WEEKLY;INTERVAL=1", 1
        items.append({"code": code, "title": title, "rrule": rrule_str, "due_in_days": due_days})

    starts_at = (
        datetime.combine(campaign.start_date, time(9, 0), tzinfo=timezone.utc)
        if campaign.start_date
        else datetime.now(timezone.utc)
    )
    ends_at = (
        datetime.combine(campaign.end_date, time(23, 59, 59), tzinfo=timezone.utc)
        if campaign.end_date
        else None
    )

    try:
        return await delivery.sync_subject_recurring_rules(
            campaign.organization_id,
            subject_type="revenue.ad_campaign",
            subject_id=campaign.id,
            target_status=target_status,
            actor_user_id=actor_user_id,
            owner_user_id=campaign.owner_user_id,
            owning_unit_id=campaign.team_unit_id,
            items=items,
            starts_at=starts_at,
            ends_at=ends_at,
        )
    except DeliveryServiceUnavailableError:
        logger.warning("Recurring task sync skipped for campaign %s: delivery unreachable", campaign.id)
        return None


async def persist_recurring_rule_ids(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    rule_ids: list[str],
) -> CampaignResponse:
    row = await get_campaign(session, org_id, campaign_id)
    row.recurring_rule_ids = rule_ids
    row.updated_at = _now()
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


def _norm_campaign_key(value: Optional[str]) -> Optional[str]:
    cleaned = (value or "").strip().lower()
    return cleaned or None


def _fuzzy_campaign_key(value: Optional[str]) -> str:
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


class CampaignMatcher:
    """Case-insensitive campaign matcher prioritizing utm_campaign > campaign_no > name."""

    def __init__(self, campaigns: list[AdCampaign]) -> None:
        self.by_id: dict[uuid.UUID, AdCampaign] = {c.id: c for c in campaigns}
        self._by_utm: dict[str, AdCampaign] = {}
        self._by_no: dict[str, AdCampaign] = {}
        self._by_name: dict[str, AdCampaign] = {}
        self._by_fuzzy: dict[str, list[AdCampaign]] = defaultdict(list)
        for campaign in campaigns:
            if key := _norm_campaign_key(campaign.utm_campaign):
                self._by_utm.setdefault(key, campaign)
            if key := _norm_campaign_key(campaign.campaign_no):
                self._by_no.setdefault(key, campaign)
            if key := _norm_campaign_key(campaign.name):
                self._by_name.setdefault(key, campaign)
            for label in (campaign.utm_campaign, campaign.name):
                fkey = _fuzzy_campaign_key(label)
                if fkey and campaign not in self._by_fuzzy[fkey]:
                    self._by_fuzzy[fkey].append(campaign)

    def match_exact(self, text: Optional[str]) -> Optional[AdCampaign]:
        campaign, reason = self.match_with_reason(text, allow_similar=False)
        return campaign if reason else None

    def match_with_reason(
        self, text: Optional[str], *, allow_similar: bool = True
    ) -> tuple[Optional[AdCampaign], Optional[str]]:
        key = _norm_campaign_key(text)
        if not key:
            return None, None
        if key in self._by_utm:
            return self._by_utm[key], "exact_utm"
        if key in self._by_no:
            return self._by_no[key], "exact_code"
        if key in self._by_name:
            return self._by_name[key], "exact_name"
        if allow_similar:
            fkey = _fuzzy_campaign_key(text)
            if fkey and len(self._by_fuzzy.get(fkey, [])) == 1:
                return self._by_fuzzy[fkey][0], "similar_name"
        return None, None


async def load_campaign_matcher(session: AsyncSession, org_id: uuid.UUID) -> CampaignMatcher:
    campaigns = list(
        (
            await session.execute(
                select(AdCampaign)
                .where(AdCampaign.organization_id == org_id)
                .order_by(AdCampaign.created_at.desc(), AdCampaign.id.desc())
            )
        ).scalars().all()
    )
    return CampaignMatcher(campaigns)


async def match_campaign_text(
    session: AsyncSession, org_id: uuid.UUID, text: Optional[str]
) -> Optional[AdCampaign]:
    key = _norm_campaign_key(text)
    if not key:
        return None
    rows = list(
        (
            await session.execute(
                select(AdCampaign)
                .where(
                    AdCampaign.organization_id == org_id,
                    or_(
                        func.lower(func.trim(AdCampaign.utm_campaign)) == key,
                        func.lower(func.trim(AdCampaign.campaign_no)) == key,
                        func.lower(func.trim(AdCampaign.name)) == key,
                    ),
                )
                .order_by(AdCampaign.created_at.desc(), AdCampaign.id.desc())
            )
        ).scalars().all()
    )
    return CampaignMatcher(rows).match_exact(text)


async def campaigns_by_ids(
    session: AsyncSession, org_id: uuid.UUID, campaign_ids: set[uuid.UUID]
) -> dict[uuid.UUID, AdCampaign]:
    if not campaign_ids:
        return {}
    rows = list(
        (
            await session.execute(
                select(AdCampaign).where(
                    AdCampaign.organization_id == org_id,
                    AdCampaign.id.in_(campaign_ids),
                )
            )
        ).scalars().all()
    )
    return {row.id: row for row in rows}


async def suggest_legacy_lead_matches(
    session: AsyncSession, org_id: uuid.UUID
) -> list[LegacyLeadMatchSuggestion]:
    """Non-destructive suggestion list for leads that still carry free-text company_ref without campaign_id."""
    rows = (
        await session.execute(
            select(Lead.id, Lead.company_ref)
            .where(
                Lead.organization_id == org_id,
                Lead.campaign_id.is_(None),
                Lead.company_ref.is_not(None),
            )
            .order_by(Lead.created_at.desc(), Lead.id.desc())
        )
    ).all()

    grouped: dict[str, list[uuid.UUID]] = defaultdict(list)
    for lead_id, ref in rows:
        cleaned = (ref or "").strip()
        if cleaned:
            grouped[cleaned].append(lead_id)

    if not grouped:
        return []

    matcher = await load_campaign_matcher(session, org_id)
    suggestions: list[LegacyLeadMatchSuggestion] = []
    for ref_text, lead_ids in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0].lower())):
        matched, reason = matcher.match_with_reason(ref_text, allow_similar=True)
        suggestions.append(
            LegacyLeadMatchSuggestion(
                company_ref=ref_text,
                lead_count=len(lead_ids),
                sample_lead_ids=lead_ids[:5],
                suggested_campaign_id=matched.id if matched else None,
                suggested_campaign_no=matched.campaign_no if matched else None,
                suggested_campaign_name=matched.name if matched else None,
                match_reason=reason,
            )
        )
    return suggestions


async def apply_legacy_lead_matches(
    session: AsyncSession,
    org_id: uuid.UUID,
    mappings: list[LegacyLeadMatchMapping],
) -> LegacyLeadMatchApplyResponse:
    """Confirm and apply explicit company_ref -> campaign_id links without altering Lead.company_ref."""
    normalized: dict[str, uuid.UUID] = {}
    for item in mappings:
        ref_key = item.company_ref.strip()
        if not ref_key:
            raise RevenueServiceError(422, "INVALID_MAPPING", "company_ref must not be blank")
        if ref_key in normalized:
            raise RevenueServiceError(422, "DUPLICATE_MAPPING", f"Duplicate mapping for '{ref_key}'")
        normalized[ref_key] = item.campaign_id

    found = await campaigns_by_ids(session, org_id, set(normalized.values()))
    for cid in normalized.values():
        if cid not in found:
            raise CampaignNotFoundError(str(cid))

    leads = list(
        (
            await session.execute(
                select(Lead).where(
                    Lead.organization_id == org_id,
                    Lead.campaign_id.is_(None),
                    Lead.company_ref.is_not(None),
                    func.trim(Lead.company_ref).in_(set(normalized.keys())),
                )
            )
        ).scalars().all()
    )

    matched_refs: set[str] = set()
    updated = 0
    for lead in leads:
        ref_key = (lead.company_ref or "").strip()
        target_campaign_id = normalized.get(ref_key)
        if target_campaign_id is not None:
            lead.campaign_id = target_campaign_id
            lead.version += 1
            matched_refs.add(ref_key)
            updated += 1

    await session.flush()
    return LegacyLeadMatchApplyResponse(matched_groups=len(matched_refs), updated_leads=updated)
