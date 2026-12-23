import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

import permissions
from config import settings
from dependencies import (
    PROSPECTING_ONLY,
    Apollo,
    CurrentActor,
    DatabaseSession,
    Identity,
    OrgId,
    UserId,
    require_permission,
    require_signed_in,
)
from exceptions import ParentProspectInvalidError
from schemas.common import PageResponse
from schemas.prospect import (
    ApolloSaveRequest,
    AvailabilityResponse,
    CreditUseResolution,
    CreditUseResponse,
    ApolloSaveResult,
    ApolloSearchRequest,
    ApolloSearchResult,
    CountryRuleResponse,
    CountryRulesResponse,
    CountryRuleUpdate,
    CreditUsageResponse,
    DoNotContactCreate,
    DoNotContactResponse,
    ProspectAssign,
    ProspectBulkResult,
    ProspectBulkStatus,
    ProspectSource,
    ProspectStatus,
    ProspectMatches,
    ProspectReject,
    ProspectResponse,
    ProspectToLead,
    ProspectToLeadResult,
    ProspectUpdate,
    RevealResult,
    SavedSearchCreate,
    SavedSearchResponse,
    SavedSearchUpdate,
)
from services import notifications, prospect_admin, prospect_credits as credits, prospect_contact, prospect_service

# The one route any signed-in person may ask, whatever their organization: the website uses it to
# show or hide the Prospects page.
availability_router = APIRouter(prefix="/prospects", tags=["prospects"])


@availability_router.get("/availability", response_model=AvailabilityResponse, dependencies=[Depends(require_signed_in)])
async def get_availability(actor: CurrentActor) -> AvailabilityResponse:
    """Whether prospecting is open to the caller's organization, and whether Apollo has a key on this server."""
    available = settings.prospecting_organization_id is not None and actor.organization_id == settings.prospecting_organization_id
    return AvailabilityResponse(available=available, apollo_configured=available and bool(settings.apollo_api_key))


# Every other route here is open to one organization only (see dependencies.require_prospecting_organization).
router = APIRouter(prefix="/prospects", tags=["prospects"], dependencies=[PROSPECTING_ONLY])

CAN_READ = Depends(require_permission(permissions.PROSPECT_READ))
CAN_WRITE = Depends(require_permission(permissions.PROSPECT_WRITE))
CAN_WRITE_LEADS = Depends(require_permission(permissions.LEAD_WRITE))
CAN_SPEND = Depends(require_permission(permissions.PROSPECT_SPEND_CREDITS))
CAN_REVEAL_MOBILE = Depends(require_permission(permissions.PROSPECT_REVEAL_MOBILE))
CAN_MANAGE = Depends(require_permission(permissions.PROSPECT_MANAGE))


def _etag(response: Response, prospect: ProspectResponse) -> None:
    response.headers["ETag"] = f'"{prospect.version}"'


# ---------------------------------------------------------------- the list


@router.get("", response_model=PageResponse[ProspectResponse], dependencies=[CAN_READ])
async def list_prospects(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[ProspectStatus] = Query(None, description="new, shortlisted, rejected or added_as_lead"),
    source: Optional[ProspectSource] = Query(None, description="apollo, opencorporates, companies_house, colorado, domain_feed or manual"),
    country: Optional[str] = Query(None, description="Two-letter country code, or 'unknown'"),
    owner_user_id: Optional[uuid.UUID] = Query(None, description="Only prospects this person handles"),
    q: Optional[str] = Query(None, description="Company, contact, email, domain, registry number or city contains (2 characters or more)"),
    incorporated_from: Optional[date] = Query(None, description="Incorporated on or after this date"),
    incorporated_to: Optional[date] = Query(None, description="Incorporated on or before this date"),
    has_contact: Optional[bool] = Query(None, description="true: has an email or phone; false: has neither"),
    parent_prospect_id: Optional[uuid.UUID] = Query(None, description="Only the people saved from this company or domain prospect"),
    limit: int = Query(25, ge=1, le=100),
    page: int = Query(1, ge=1, description="Page number, from 1; page.total says how many match"),
) -> PageResponse[ProspectResponse]:
    """Prospects, newest first, by numbered pages."""
    return await prospect_service.list_prospects(
        session, org_id, status=status, source=source, country=country, owner_user_id=owner_user_id, q=q,
        incorporated_from=incorporated_from, incorporated_to=incorporated_to, has_contact=has_contact,
        parent_prospect_id=parent_prospect_id, page=page, limit=limit,
    )


# ---------------------------------------------------------------- Apollo search (static paths before /{prospect_id})


@router.post("/apollo-search", response_model=ApolloSearchResult, dependencies=[CAN_WRITE])
async def search_apollo(
    payload: ApolloSearchRequest, session: DatabaseSession, org_id: OrgId, apollo: Apollo
) -> ApolloSearchResult:
    """Search Apollo's people (0 credits; no email or phone yet). Saves nothing; results already saved say `prospect_id`."""
    return await prospect_admin.apollo_search(session, org_id, payload, apollo)


@router.post("/apollo-search/save", response_model=ApolloSaveResult, dependencies=[CAN_WRITE])
async def save_apollo_results(
    payload: ApolloSaveRequest, session: DatabaseSession, org_id: OrgId
) -> ApolloSaveResult:
    """Save the picked search results as prospects. A person saved before comes back under `existing`."""
    await credits.lock_admin(session, org_id)  # first: see lock_admin
    parent = None
    if payload.parent_prospect_id is not None:
        parent = await prospect_service.get_prospect_row(session, org_id, payload.parent_prospect_id)
        if parent.kind not in ("company", "domain"):
            raise ParentProspectInvalidError()
    created, existing = await prospect_service.save_apollo_people(session, org_id, payload.people, payload.country, parent)
    await session.commit()
    return ApolloSaveResult(
        created=await prospect_service.prospect_responses(session, org_id, created),
        existing=await prospect_service.prospect_responses(session, org_id, existing),
    )


@router.post("/status-changes", response_model=ProspectBulkResult, dependencies=[CAN_WRITE])
async def change_status_in_bulk(
    payload: ProspectBulkStatus, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> ProspectBulkResult:
    """
    Shortlist or reject up to 100 prospects. All or nothing: when any can't be changed, 409
    PROSPECTS_NOT_UPDATABLE names them in `meta.prospects` and nothing changes.
    """
    rows = await prospect_service.bulk_status(session, org_id, payload, actor)
    updated = await prospect_service.prospect_responses(session, org_id, rows)
    await session.commit()
    return ProspectBulkResult(updated=updated)


@router.post(
    "/credit-uses/{use_id}/resolution", response_model=CreditUseResponse, dependencies=[CAN_MANAGE]
)
async def resolve_credit_use(
    use_id: uuid.UUID, payload: CreditUseResolution, session: DatabaseSession, org_id: OrgId
) -> CreditUseResponse:
    """
    Say what happened to a hold that never finished (a reveal that timed out, a mobile result that is gone):
    `charged` settles it at the held amount, `not_charged` releases it and clears a stuck mobile state so
    the reveal can be tried again. 409 CREDIT_USE_TOO_RECENT (under 5 minutes), CREDIT_USE_NOT_OPEN,
    REVEAL_STILL_PENDING (a mobile Apollo is still working on).
    """
    use = await prospect_contact.resolve_credit_use(session, org_id, use_id, payload.outcome)
    return CreditUseResponse.model_validate(use)


@router.get("/credit-usage", response_model=CreditUsageResponse, dependencies=[CAN_READ])
async def get_credit_usage(
    session: DatabaseSession, org_id: OrgId,
    month: Optional[str] = Query(None, description="YYYY-MM by India's date; default this month"),
) -> CreditUsageResponse:
    """Apollo credits this month: the limit, what was spent, what running reveals hold, what is left."""
    return await prospect_admin.credit_usage(session, org_id, month)


# ---------------------------------------------------------------- saved searches


@router.get("/searches", response_model=list[SavedSearchResponse], dependencies=[CAN_READ])
async def list_saved_searches(session: DatabaseSession, org_id: OrgId) -> list[SavedSearchResponse]:
    return [SavedSearchResponse.model_validate(row) for row in await prospect_admin.list_searches(session, org_id)]


@router.post("/searches", response_model=SavedSearchResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_saved_search(
    payload: SavedSearchCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> SavedSearchResponse:
    row = await prospect_admin.create_search(session, org_id, user_id, payload)
    response = SavedSearchResponse.model_validate(row)
    await session.commit()
    return response


@router.patch("/searches/{search_id}", response_model=SavedSearchResponse, dependencies=[CAN_WRITE])
async def update_saved_search(
    search_id: uuid.UUID, payload: SavedSearchUpdate, session: DatabaseSession, org_id: OrgId
) -> SavedSearchResponse:
    row = await prospect_admin.update_search(session, org_id, search_id, payload)
    response = SavedSearchResponse.model_validate(row)
    await session.commit()
    return response


@router.delete("/searches/{search_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_saved_search(search_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> Response:
    await prospect_admin.delete_search(session, org_id, search_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- country rules


@router.get("/country-rules", response_model=CountryRulesResponse, dependencies=[CAN_READ])
async def list_country_rules(session: DatabaseSession, org_id: OrgId) -> CountryRulesResponse:
    """
    The rules that apply: the built-in ones (US, GB, IN: email_allowed) and the reviewed ones. Any other country,
    and an unknown one, is blocked. email_allowed lets an email and a mobile be revealed, call_only a mobile only,
    blocked nothing.
    """
    return await prospect_admin.list_country_rules(session, org_id)


@router.put("/country-rules/{country}", response_model=CountryRuleResponse, dependencies=[CAN_MANAGE])
async def set_country_rule(
    country: str, payload: CountryRuleUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> CountryRuleResponse:
    """Review a country: email_allowed, call_only or blocked. Leads already made are not touched."""
    response = await prospect_admin.set_country_rule(session, org_id, user_id, country, payload)
    await session.commit()
    return response


# ---------------------------------------------------------------- do not contact


@router.get("/do-not-contact", response_model=list[DoNotContactResponse], dependencies=[CAN_READ])
async def list_do_not_contact(session: DatabaseSession, org_id: OrgId) -> list[DoNotContactResponse]:
    return [DoNotContactResponse.model_validate(r) for r in await prospect_admin.list_do_not_contact(session, org_id)]


@router.post(
    "/do-not-contact", response_model=list[DoNotContactResponse], status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_do_not_contact(
    payload: DoNotContactCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> list[DoNotContactResponse]:
    """Block an email, a phone number (with country code) and/or a domain from every source. One entry each."""
    rows = await prospect_admin.add_do_not_contact(session, org_id, user_id, payload)
    response = [DoNotContactResponse.model_validate(r) for r in rows]
    await session.commit()
    return response


@router.delete("/do-not-contact/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_MANAGE])
async def remove_do_not_contact(entry_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> Response:
    await prospect_admin.remove_do_not_contact(session, org_id, entry_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- one prospect


@router.get("/{prospect_id}", response_model=ProspectResponse, dependencies=[CAN_READ])
async def get_prospect(prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, response: Response) -> ProspectResponse:
    row = await prospect_service.get_prospect_row(session, org_id, prospect_id)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    _etag(response, prospect)
    return prospect


@router.patch("/{prospect_id}", response_model=ProspectResponse, dependencies=[CAN_WRITE])
async def update_prospect(
    prospect_id: uuid.UUID, payload: ProspectUpdate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor,
    response: Response, if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ProspectResponse:
    """Correct a prospect's details (If-Match required). The person handling it or a sales manager."""
    row = await prospect_service.update_prospect(session, org_id, prospect_id, payload, actor, if_match)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    await session.commit()
    _etag(response, prospect)
    return prospect


@router.post("/{prospect_id}/shortlist", response_model=ProspectResponse, dependencies=[CAN_WRITE])
async def shortlist_prospect(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ProspectResponse:
    row = await prospect_service.shortlist(session, org_id, prospect_id, actor, if_match)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    await session.commit()
    _etag(response, prospect)
    return prospect


@router.post("/{prospect_id}/reject", response_model=ProspectResponse, dependencies=[CAN_WRITE])
async def reject_prospect(
    prospect_id: uuid.UUID, payload: ProspectReject, session: DatabaseSession, org_id: OrgId, actor: CurrentActor,
    response: Response, if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ProspectResponse:
    row = await prospect_service.reject(session, org_id, prospect_id, payload, actor, if_match)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    await session.commit()
    _etag(response, prospect)
    return prospect


@router.post("/{prospect_id}/assign", response_model=ProspectResponse, dependencies=[CAN_WRITE])
async def assign_prospect(
    prospect_id: uuid.UUID, payload: ProspectAssign, session: DatabaseSession, org_id: OrgId, actor: CurrentActor,
    identity: Identity, response: Response, if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ProspectResponse:
    """Take it yourself, or (with `revenue.lead.assign`) give it to someone who may work prospects; no `to_user_id` frees it."""
    row = await prospect_service.assign(session, org_id, prospect_id, payload, actor, identity, if_match)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    await session.commit()
    _etag(response, prospect)
    return prospect


@router.get("/{prospect_id}/matches", response_model=ProspectMatches, dependencies=[CAN_READ])
async def get_prospect_matches(prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> ProspectMatches:
    """Existing leads and customers that may be the same business (registry number + country, domain, email, name)."""
    row = await prospect_service.get_prospect_row(session, org_id, prospect_id)
    return await prospect_service.find_prospect_matches(session, org_id, row)


@router.post(
    "/{prospect_id}/lead", response_model=ProspectToLeadResult, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, CAN_WRITE_LEADS],
)
async def add_prospect_as_lead(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, identity: Identity,
    response: Response, payload: ProspectToLead = ProspectToLead(),
) -> ProspectToLeadResult:
    """
    Add the prospect as a lead (code, history and call task as for any lead; source = the prospect's
    source; consent recorded as not given). 201 with the new lead, 200 with the same lead when it
    was already added. 409 COUNTRY_BLOCKED, DO_NOT_CONTACT, or PROSPECT_MATCHES_FOUND (unless `confirm_matches`).
    """
    row, lead, created = await prospect_service.add_as_lead(session, org_id, prospect_id, payload, actor, identity)
    prospect = await prospect_service.prospect_response(session, org_id, row)
    await session.commit()
    if created and lead.owner and lead.owner.id != actor.user_id:
        notifications.lead_assigned(actor, lead)
    if not created:
        response.status_code = status.HTTP_200_OK
    return ProspectToLeadResult(prospect=prospect, lead=lead, created=created)


@router.post("/{prospect_id}/email-reveal", response_model=RevealResult, dependencies=[CAN_SPEND])
async def reveal_prospect_email(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, apollo: Apollo
) -> RevealResult:
    """
    Reveal the person's email with Apollo (1 credit). Never twice: a revealed person returns the stored contact
    (`already_revealed`). Needs an email_allowed country and no do-not-contact entry; a rejected prospect is refused (PROSPECT_REJECTED); counts against the month's limit.
    """
    return await prospect_contact.reveal_email(session, org_id, prospect_id, actor, apollo)


@router.post("/{prospect_id}/mobile-reveal", response_model=RevealResult, dependencies=[CAN_REVEAL_MOBILE])
async def reveal_prospect_mobile(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, apollo: Apollo
) -> RevealResult:
    """
    Start a mobile reveal (holds 9 credits). The number arrives later: call the poll until `phone_status`
    is not `pending`. Needs an email_allowed or call_only country and no do-not-contact entry.
    """
    return await prospect_contact.reveal_mobile(session, org_id, prospect_id, actor, apollo)


@router.post("/{prospect_id}/mobile-reveal/poll", response_model=RevealResult, dependencies=[CAN_REVEAL_MOBILE])
async def poll_prospect_mobile(
    prospect_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor, apollo: Apollo
) -> RevealResult:
    """Collect a started mobile reveal (free). While Apollo works, `phone_status` stays pending with `retry_after_seconds`."""
    return await prospect_contact.poll_mobile(session, org_id, prospect_id, actor, apollo)
