"""The runs list and the results page: what each source and country brought, and what became of it."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import case, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import InvalidFilterError
from models.lead import Lead, LeadEvent
from models.prospect import Prospect, ProspectCreditUse, ProspectRun, ProspectSourceSetting
from schemas.common import PageMeta, PageResponse
from schemas.prospect_runs import SOURCE_NAMES, ResultRow, ResultsResponse, RunResponse
from services import prospect_credits as credits
from services.prospect_rules import normalize_country

MAX_RESULT_DAYS = 400
UNKNOWN_COUNTRY = "ZZ"  # the runs table's mark for "country not known" (the domain feed's tally rows)
RUN_SOURCES = ("opencorporates", "companies_house", "colorado", "domain_feed")


async def list_runs(
    session: AsyncSession, org_id: uuid.UUID, *, status: Optional[str], source: Optional[str],
    country: Optional[str], page: int, limit: int,
) -> PageResponse[RunResponse]:
    query = select(ProspectRun).where(ProspectRun.organization_id == org_id)
    if status:
        query = query.where(ProspectRun.status == status)
    if source:
        query = query.where(ProspectRun.source == source)
    if country:
        query = query.where(ProspectRun.country == normalize_country(country))
    total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    offset = (page - 1) * limit
    rows = list(
        (
            await session.execute(
                query.order_by(ProspectRun.started_at.desc(), ProspectRun.id.desc()).offset(offset).limit(limit)
            )
        ).scalars()
    )
    return PageResponse(
        data=[RunResponse.model_validate(row) for row in rows],
        page=PageMeta(has_more=offset + len(rows) < total, limit=limit, total=total, page=page),
    )


def _bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    """The India days [date_from, date_to] as naive UTC times: from the first midnight to the next one after the last."""
    start = datetime.combine(date_from, time.min, tzinfo=credits.IST).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=credits.IST).astimezone(timezone.utc)
    return start, end.replace(tzinfo=None)


def _blank(source: str, country: Optional[str]) -> dict:
    return {
        "source": source, "country": country, "found": 0, "shortlisted": 0, "rejected": 0, "added_as_lead": 0,
        "leads_qualified": 0, "leads_converted": 0, "apollo_credits_spent": 0, "api_calls_used": 0,
    }


async def results(session: AsyncSession, org_id: uuid.UUID, date_from: date, date_to: date) -> ResultsResponse:
    """
    Per source and country (a handful of grouped queries, none per prospect):

    - the prospects created in the period (India days), by their state now: shortlisted counts those shortlisted
      or beyond, as the earlier states are not kept; their leads, qualified if the lead ever was (its history
      has a `qualified` event, or it is qualified or converted now), and won when converted;
    - `found` from the runs' own counts for the sources that run (so prospects the cleanup deleted still count);
    - Apollo credits and calls by the day they were used; run calls from the runs.
    """
    if date_from > date_to:
        raise InvalidFilterError("from must be on or before to.")
    if (date_to - date_from).days > MAX_RESULT_DAYS:
        raise InvalidFilterError(f"Ask for at most {MAX_RESULT_DAYS} days at a time.")
    start, end = _bounds(date_from, date_to)
    rows: dict[tuple[str, Optional[str]], dict] = defaultdict(dict)

    def row(source: str, country: Optional[str]) -> dict:
        key = (source, country)
        if key not in rows:
            rows[key] = _blank(source, country)
        return rows[key]

    ever_qualified = exists().where(LeadEvent.lead_id == Lead.id, LeadEvent.event == "qualified")
    lead_qualified = case(
        (Lead.id.is_(None), 0), (Lead.status.in_(("qualified", "converted")), 1), (ever_qualified, 1), else_=0
    )
    lead_converted = case((Lead.id.is_(None), 0), (Lead.status == "converted", 1), else_=0)
    for source, country, total, shortlisted, rejected, added, qualified, converted in (
        await session.execute(
            select(
                Prospect.source, Prospect.country, func.count(Prospect.id),
                func.coalesce(func.sum(case((Prospect.status.in_(("shortlisted", "added_as_lead")), 1), else_=0)), 0),
                func.coalesce(func.sum(case((Prospect.status == "rejected", 1), else_=0)), 0),
                func.coalesce(func.sum(case((Prospect.lead_id.is_not(None), 1), else_=0)), 0),
                func.coalesce(func.sum(lead_qualified), 0), func.coalesce(func.sum(lead_converted), 0),
            )
            .select_from(Prospect)
            .outerjoin(Lead, (Lead.id == Prospect.lead_id) & (Lead.organization_id == Prospect.organization_id))
            .where(Prospect.organization_id == org_id, Prospect.created_at >= start, Prospect.created_at < end)
            .group_by(Prospect.source, Prospect.country)
        )
    ).all():
        target = row(source, country)
        target.update(
            found=total, shortlisted=int(shortlisted), rejected=int(rejected), added_as_lead=int(added),
            leads_qualified=int(qualified), leads_converted=int(converted),
        )

    for source, country, created, calls in (
        await session.execute(
            select(
                ProspectRun.source, ProspectRun.country, func.coalesce(func.sum(ProspectRun.created), 0),
                func.coalesce(func.sum(ProspectRun.calls_used), 0),
            )
            .where(
                ProspectRun.organization_id == org_id, ProspectRun.run_date >= date_from, ProspectRun.run_date <= date_to,
                ProspectRun.status != "skipped",
            )
            .group_by(ProspectRun.source, ProspectRun.country)
        )
    ).all():
        target = row(source, None if country == UNKNOWN_COUNTRY else country)
        target["found"] = int(created)  # the runs' count replaces the count of prospects still there
        target["api_calls_used"] += int(calls)

    uses = (
        select(
            Prospect.country.label("country"),
            func.coalesce(func.sum(ProspectCreditUse.spent), 0).label("spent"),
            func.count(ProspectCreditUse.id).label("calls"),
        )
        .select_from(ProspectCreditUse)
        .outerjoin(Prospect, Prospect.id == ProspectCreditUse.prospect_id)
        .where(
            ProspectCreditUse.organization_id == org_id, ProspectCreditUse.provider == credits.PROVIDER,
            ProspectCreditUse.status.in_(("settled", "reserved")), ProspectCreditUse.created_at >= start,
            ProspectCreditUse.created_at < end, ProspectCreditUse.prospect_id.is_not(None),
        )
        .group_by(Prospect.country)
    )
    for country, spent, calls in (await session.execute(uses)).all():
        target = row("apollo", country)
        target["apollo_credits_spent"] += int(spent)
        target["api_calls_used"] += int(calls)
    lead_country = Lead.attributes["country"].as_string()
    lead_uses = (
        select(
            lead_country, func.coalesce(func.sum(ProspectCreditUse.spent), 0), func.count(ProspectCreditUse.id)
        )
        .select_from(ProspectCreditUse)
        .outerjoin(Lead, Lead.id == ProspectCreditUse.lead_id)
        .where(
            ProspectCreditUse.organization_id == org_id, ProspectCreditUse.provider == credits.PROVIDER,
            ProspectCreditUse.status.in_(("settled", "reserved")), ProspectCreditUse.created_at >= start,
            ProspectCreditUse.created_at < end, ProspectCreditUse.prospect_id.is_(None),
            ProspectCreditUse.lead_id.is_not(None),
        )
        .group_by(lead_country)
    )
    for country, spent, calls in (await session.execute(lead_uses)).all():
        target = row("apollo", country.upper() if isinstance(country, str) and len(country) == 2 else None)
        target["apollo_credits_spent"] += int(spent)
        target["api_calls_used"] += int(calls)

    costs = {
        setting.source: setting
        for setting in (
            await session.execute(select(ProspectSourceSetting).where(ProspectSourceSetting.organization_id == org_id))
        ).scalars()
    }
    for source, setting in costs.items():  # a source with a typed cost is listed even when it brought nothing
        if setting.monthly_cost is not None and not any(key[0] == source for key in rows):
            row(source, None)
    order = {name: position for position, name in enumerate(SOURCE_NAMES)}
    result_rows = []
    for (source, country), values in sorted(rows.items(), key=lambda item: (order.get(item[0][0], 99), item[0][1] or "~")):
        setting = costs.get(source)
        result_rows.append(
            ResultRow(
                **values,
                monthly_cost=float(setting.monthly_cost) if setting and setting.monthly_cost is not None else None,
                cost_currency=setting.cost_currency if setting and setting.monthly_cost is not None else None,
            )
        )
    return ResultsResponse(date_from=date_from, date_to=date_to, rows=result_rows)
