"""Marketing / Ads campaigns CRUD, daily results, and CRM ROI calculations (AD-2)."""

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    CampaignNotFoundError,
    ClientNotFoundError,
    DuplicateCodeError,
    InvalidStateTransitionError,
    PreconditionRequiredError,
    RevenueServiceError,
    VersionConflictError,
)
from models.campaign import AdCampaign, AdCampaignDaily
from models.client import Client
from models.client_service import ClientServiceRecord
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
)
from schemas.common import PageMeta, PageResponse

ALLOWED_CHECKLIST_ITEMS = (
    "daily_spend_check",
    "weekly_optimisation",
    "weekly_client_report",
    "monthly_billing",
)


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
    if client_service_id is not None:
        sid = (
            await session.execute(
                select(ClientServiceRecord.id).where(
                    ClientServiceRecord.id == client_service_id,
                    ClientServiceRecord.organization_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if sid is None:
            raise RevenueServiceError(404, "CLIENT_SERVICE_NOT_FOUND", "Client service not found")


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
    return (await _to_responses(session, org_id, [row]))[0]


async def update_campaign(
    session: AsyncSession,
    org_id: uuid.UUID,
    campaign_id: uuid.UUID,
    if_match: Optional[str],
    data: CampaignUpdate,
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

    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]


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

    row.status = to_status
    if to_status == "live" and row.approved_budget_amount is None:
        row.approved_budget_amount = row.budget_amount
    row.updated_at = _now()
    row.version += 1
    await session.flush()
    return (await _to_responses(session, org_id, [row]))[0]
