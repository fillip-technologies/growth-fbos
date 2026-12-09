from datetime import date
from typing import Annotated, Optional

import httpx
from fastapi import APIRouter, Depends, Header, Query
import uuid

from dependencies import Authorization, CurrentActor, get_bearer_token, get_http_client, get_identity_client, require_permission
from schemas.inbox import Inbox
from services.approvals_inbox import load_inbox
import permissions
from schemas.ceo import CeoScreen
from schemas.home import HomeSummary
from services.aggregation_service import aggregation_service
from services.ceo_service import load_ceo_screen
from services.identity_client import Actor, IdentityClient

router = APIRouter()


@router.get("/home", response_model=HomeSummary, tags=["aggregated-screens"])
async def get_home_summary(token: str = Depends(get_bearer_token)) -> HomeSummary:
    return await aggregation_service.get_home_summary(token)


@router.get("/screens/ceo", response_model=CeoScreen, tags=["aggregated-screens"])
async def get_ceo_screen(
    authorization: Authorization,
    actor: Annotated[Actor, Depends(require_permission(permissions.CEO_DASHBOARD_READ))],
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    from_date: Optional[date] = Query(None, alias="from", description="First day; defaults to the 1st of this month"),
    to_date: Optional[date] = Query(None, alias="to", description="Last day; defaults to today"),
    compare: str = Query("previous_period", pattern="^previous_period$", description="What to compare with"),
) -> CeoScreen:
    """The CEO Command Center: every company's revenue, delivery, people, health, costs and alerts,
    added up, each card with the period before. Sensitive figures need the financials permission."""
    return await load_ceo_screen(actor, authorization, identity, http, from_date, to_date)


@router.get("/approvals/inbox", response_model=Inbox, tags=["aggregated-screens"])
async def get_approvals_inbox(
    authorization: Authorization,
    actor: CurrentActor,
    http: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    kind: Optional[str] = Query(None, description="Only one kind, e.g. finance.expense, delivery.task, people.role_change"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> Inbox:
    """
    Everything waiting for the caller's decision, from approvals, task reviews and role changes,
    oldest first, with the total (gap plan C4.1). Every signed-in user: it shows only their own
    items, and each service applies its own rules to the caller's token. `sources` says which
    parts answered.
    """
    return await load_inbox(http, authorization, x_organization_id or actor.organization_id, kind, limit, offset)
