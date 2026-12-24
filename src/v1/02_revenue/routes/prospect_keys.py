"""A company's own provider keys for Prospecting (Apollo, OpenCorporates, Companies House) and its limits."""

from fastapi import APIRouter, Depends, Request, Response, status

import permissions
from dependencies import CurrentActor, DatabaseSession, OrgId, get_provider_http, require_permission
from schemas.prospect_keys import KeyCheckResult, KeyProvider, KeyResponse, KeyUpdate
from services import prospect_keys

# Served before the routes of one prospect (`/{prospect_id}`) so that `keys` is not read as a prospect's id.
router = APIRouter(prefix="/prospects/keys", tags=["prospects"])

CAN_READ = Depends(require_permission(permissions.PROSPECT_READ))
CAN_MANAGE = Depends(require_permission(permissions.PROSPECT_MANAGE))


@router.get("", response_model=list[KeyResponse], dependencies=[CAN_READ])
async def list_keys(session: DatabaseSession, org_id: OrgId) -> list[KeyResponse]:
    """
    The caller's company's keys, always the three providers (apollo, opencorporates, companies_house). Only whether a
    key is saved and its last 4 characters come back, never the key. `monthly_limit` is null for companies_house.
    `needs_reentry`: a key is saved but can no longer be read; enter it again.
    """
    return await prospect_keys.list_keys(session, org_id)


@router.put("/{provider}", response_model=KeyResponse, dependencies=[CAN_MANAGE])
async def put_key(provider: KeyProvider, payload: KeyUpdate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor) -> KeyResponse:
    """
    Save this company's key for the provider and/or its monthly limit (Apollo credits, OpenCorporates calls; 0 allows
    none). Leave `key` out to keep the saved key. 422 for an empty, over-long or not plain visible key (the answer never
    repeats it). 503 ENCRYPTION_UNAVAILABLE when a key is sent and the server has no valid encryption key.
    """
    response, before = await prospect_keys.put_key(session, org_id, actor, provider, payload)
    await session.commit()
    prospect_keys.record_change(org_id, actor, provider, "prospect_key.saved", before, response.last4)
    return response


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_MANAGE])
async def delete_key(provider: KeyProvider, session: DatabaseSession, org_id: OrgId, actor: CurrentActor) -> Response:
    """Remove this company's saved key for the provider (its monthly limit stays)."""
    old = await prospect_keys.delete_key(session, org_id, actor, provider)
    await session.commit()
    if old is not None:
        prospect_keys.record_change(org_id, actor, provider, "prospect_key.removed", old, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{provider}/check", response_model=KeyCheckResult, dependencies=[CAN_MANAGE])
async def check_key(provider: KeyProvider, request: Request, session: DatabaseSession, org_id: OrgId) -> KeyCheckResult:
    """
    Ask the provider whether the saved key is accepted, with a call documented as free: status ok, refused,
    rate_limited or unavailable. apollo and companies_house have such a call; opencorporates answers
    409 KEY_CHECK_NOT_AVAILABLE. 409 KEY_NOT_SAVED when there is no usable key.
    """
    http = get_provider_http(request)
    return await prospect_keys.check_key(session, org_id, provider, http.apollo_client, http.companies_house_connector)
