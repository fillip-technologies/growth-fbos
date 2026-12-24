"""Prospect sources, runs and results, and the two steps from a company to a person."""

from datetime import date, timedelta
from typing import Optional
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status

import permissions
from config import settings
from dependencies import (
    Apollo,
    Connectors,
    CurrentActor,
    DatabaseSession,
    OrgId,
    SiteReader,
    UserId,
    get_run_session_factory,
    require_permission,
)
from exceptions import CountryBlockedError, RunAlreadyRunningError, SourceNotConfiguredError
from schemas.common import PageResponse
from schemas.prospect_runs import (
    PeopleSearchRequest,
    PeopleSearchResult,
    ResultsResponse,
    RunResponse,
    RunStart,
    RunStatus,
    SourceName,
    SourceSettingResponse,
    SourceSettingUpdate,
    WebsiteCheckResult,
)
from services.company_sources import CompanyConnectors
from services import prospect_company, prospect_keys, prospect_results, prospect_runs, prospect_sources
from services.prospect_rules import country_overrides, effective_rule, normalize_country, BLOCKED
from services.prospect_runs import RunAlreadyRunning, india_today

# Listed before the routes of one prospect (`/{prospect_id}`) so that `sources`, `runs` and `results`
# are not read as a prospect's id.
router = APIRouter(prefix="/prospects", tags=["prospects"])

CAN_READ = Depends(require_permission(permissions.PROSPECT_READ))
CAN_WRITE = Depends(require_permission(permissions.PROSPECT_WRITE))
CAN_MANAGE = Depends(require_permission(permissions.PROSPECT_MANAGE))


# ---------------------------------------------------------------- source settings


def _describe(item: SourceSettingResponse, connectors: CompanyConnectors, apollo_saved: bool) -> SourceSettingResponse:
    """Fills `configured` (the caller's company saved the source's key) and `runs_automatically` (this server runs it by itself)."""
    connector = connectors.get(item.source)
    item.configured = (
        connector.configured if connector is not None
        else True if item.source == "domain_feed" else apollo_saved if item.source == "apollo" else False
    )
    if item.source == "apollo":
        item.runs_automatically = False
    elif item.source == "domain_feed":
        item.runs_automatically = settings.prospect_runs_enabled and settings.prospect_domain_polling_enabled
    else:
        item.runs_automatically = settings.prospect_runs_enabled
    return item


@router.get("/sources", response_model=list[SourceSettingResponse], dependencies=[CAN_READ])
async def list_sources(session: DatabaseSession, org_id: OrgId, connectors: Connectors) -> list[SourceSettingResponse]:
    """
    The settings of every source (opencorporates, companies_house, colorado, domain_feed, apollo): all off until a
    manager turns them on. `configured` says whether the caller's company has saved the source's key.
    """
    sources = await prospect_sources.list_sources(session, org_id)
    apollo_saved = await prospect_keys.get_key(session, org_id, prospect_keys.APOLLO) is not None
    for item in sources:
        _describe(item, connectors, apollo_saved)
    return sources


@router.put("/sources/{source}", response_model=SourceSettingResponse, dependencies=[CAN_MANAGE])
async def put_source(
    source: SourceName, payload: SourceSettingUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId,
    connectors: Connectors,
) -> SourceSettingResponse:
    """
    Save a source's settings (send every field). `enabled` switches its daily run on; `countries` are the countries it
    asks for (a country whose rule is blocked is skipped); `monthly_cost` with `cost_currency` is typed by hand.
    """
    response = await prospect_sources.put_source(session, org_id, user_id, source, payload)
    await session.commit()
    apollo_saved = await prospect_keys.get_key(session, org_id, prospect_keys.APOLLO) is not None
    return _describe(response, connectors, apollo_saved)


# ---------------------------------------------------------------- runs


@router.get("/runs", response_model=PageResponse[RunResponse], dependencies=[CAN_READ])
async def list_runs(
    session: DatabaseSession, org_id: OrgId,
    status: Optional[RunStatus] = Query(None, description="running, done, failed or skipped"),
    source: Optional[SourceName] = Query(None),
    country: Optional[str] = Query(None, description="Two-letter country code"),
    limit: int = Query(25, ge=1, le=100),
    page: int = Query(1, ge=1, description="Page number, from 1; page.total says how many match"),
) -> PageResponse[RunResponse]:
    """Runs, newest first, by numbered pages."""
    return await prospect_results.list_runs(
        session, org_id, status=status, source=source, country=country, page=page, limit=limit
    )


@router.post("/runs", response_model=RunResponse, status_code=status.HTTP_202_ACCEPTED, dependencies=[CAN_MANAGE])
async def start_run(
    payload: RunStart, background: BackgroundTasks, session: DatabaseSession, org_id: OrgId, user_id: UserId,
    connectors: Connectors, factory=Depends(get_run_session_factory),
) -> RunResponse:
    """
    Start a run now, in the background; the answer is the run (status `running`). It continues where the last run
    ended. 409 RUN_ALREADY_RUNNING, SOURCE_NOT_CONFIGURED (this company saved no key for it) or COUNTRY_BLOCKED (the country's
    rule). 422 when the registry does not cover the country (Companies House: GB, Colorado: US). Follow it with GET /prospects/runs.
    """
    country = normalize_country(payload.country)
    prospect_sources.require_supported_countries(payload.source, [country] if country else [])
    connector = connectors.get(payload.source)
    if connector is None or not connector.configured:
        raise SourceNotConfiguredError(payload.source)
    rule = effective_rule(country, await country_overrides(session, org_id))
    await session.rollback()  # nothing stays open while the run is claimed and fetched
    if rule.rule == BLOCKED:
        raise CountryBlockedError(country, rule.rule, "ask a company registry for its new companies")
    try:
        run, execute = await prospect_runs.start_manual_run(factory, connectors, org_id, user_id, payload.source, country)
    except RunAlreadyRunning:
        raise RunAlreadyRunningError() from None
    background.add_task(execute)
    return RunResponse.model_validate(run)


# ---------------------------------------------------------------- results


@router.get("/results", response_model=ResultsResponse, dependencies=[CAN_READ])
async def get_results(
    session: DatabaseSession, org_id: OrgId,
    date_from: Optional[date] = Query(None, alias="from", description="First India date (default: 29 days before `to`)"),
    date_to: Optional[date] = Query(None, alias="to", description="Last India date, included (default: today)"),
) -> ResultsResponse:
    """What each source and country brought in the period, and what became of it; fields are explained in ResultRow."""
    end = date_to or india_today()
    return await prospect_results.results(session, org_id, date_from or end - timedelta(days=29), end)


# ---------------------------------------------------------------- from a company to a person


@router.post("/{prospect_id}/website-check", response_model=WebsiteCheckResult, dependencies=[CAN_WRITE])
async def check_website(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, reader: SiteReader
) -> WebsiteCheckResult:
    """
    Read the prospect's website (home page and up to 3 contact or about pages) and fill its blank email and phone.
    Free. 200 always when the prospect has a website; `filled` and `reason` say what happened. 409 PROSPECT_HAS_NO_WEBSITE.
    """
    result = await prospect_company.website_check(session, org_id, prospect_id, actor, reader)
    await session.commit()
    return result


@router.post("/{prospect_id}/people-search", response_model=PeopleSearchResult, dependencies=[CAN_WRITE])
async def search_people_at_company(
    prospect_id: uuid.UUID, payload: PeopleSearchRequest, session: DatabaseSession, org_id: OrgId,
    actor: CurrentActor, apollo: Apollo,
) -> PeopleSearchResult:
    """
    Find the people at a company or domain prospect through Apollo's free search by domain. Without a domain,
    `search_companies_by_name` returns candidate companies (1 credit a page; needs spend_credits) and never picks one:
    search again with the chosen `domain`. Save the picked people with POST /prospects/apollo-search/save and
    `parent_prospect_id`. 409 PROSPECT_NEEDS_DOMAIN, CREDIT_LIMIT_REACHED.
    """
    return await prospect_company.people_search(session, org_id, prospect_id, actor, payload, apollo)
