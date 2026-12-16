from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, require_permission
from exceptions import PermissionDeniedError
import permissions
from schemas.amc import (
    AmcPlanCreate,
    AmcPlanDetailResponse,
    AmcPlanResponse,
    AmcPlanStatusUpdate,
    AmcPlanUpdate,
    AmcPlanVersionResponse,
)
from schemas.common import PageResponse
from services.amc_plans import AmcPlanService
from services.identity_client import Actor

router = APIRouter(prefix="/amc-plans", tags=["amc"])

CAN_MANAGE = Depends(require_permission(permissions.AMC_PLAN_MANAGE))


async def require_amc_plan_read(actor: CurrentActor) -> Actor:
    """Route guard: reading AMC plans needs revenue.amc.read or revenue.offering.read."""
    if not (actor.has(permissions.AMC_READ) or actor.has("revenue.offering.read")):
        raise PermissionDeniedError(permissions.AMC_READ)
    return actor


CAN_READ = Depends(require_amc_plan_read)


@router.post("", response_model=AmcPlanResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_amc_plan(
    payload: AmcPlanCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
) -> AmcPlanResponse:
    """Create a new versioned AMC plan."""
    plan = await AmcPlanService.create_plan(session=session, org_id=org_id, payload=payload, actor_user_id=user_id)
    await session.commit()
    response.headers["ETag"] = f'"{plan.version}"'
    response.headers["Location"] = f"/api/revenue/v1/amc-plans/{plan.id}"
    return plan


@router.get("", response_model=PageResponse[AmcPlanResponse], dependencies=[CAN_READ])
async def list_amc_plans(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="Filter by status: active, retired"),
    q: Optional[str] = Query(None, description="Search by plan code or name"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AmcPlanResponse]:
    """List AMC plans."""
    return await AmcPlanService.list_plans(session=session, org_id=org_id, status=status, q=q, limit=limit, cursor=cursor)


@router.get("/{plan_id}", response_model=AmcPlanDetailResponse, dependencies=[CAN_READ])
async def get_amc_plan(
    plan_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> AmcPlanDetailResponse:
    """Get an AMC plan with its version history."""
    plan = await AmcPlanService.get_plan(session=session, org_id=org_id, plan_id=plan_id)
    response.headers["ETag"] = f'"{plan.version}"'
    return plan


@router.get("/{plan_id}/versions/{version_no}", response_model=AmcPlanVersionResponse, dependencies=[CAN_READ])
async def get_amc_plan_version(
    plan_id: uuid.UUID,
    version_no: int,
    session: DatabaseSession,
    org_id: OrgId,
) -> AmcPlanVersionResponse:
    """Get a specific historical version of an AMC plan."""
    return await AmcPlanService.get_plan_version(session=session, org_id=org_id, plan_id=plan_id, version_no=version_no)


@router.put("/{plan_id}", response_model=AmcPlanResponse, dependencies=[CAN_MANAGE])
async def update_amc_plan(
    plan_id: uuid.UUID,
    payload: AmcPlanUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> AmcPlanResponse:
    """Update an AMC plan (creates a new version when terms change)."""
    plan = await AmcPlanService.update_plan(
        session=session, org_id=org_id, plan_id=plan_id, payload=payload, if_match=if_match, actor_user_id=user_id
    )
    await session.commit()
    response.headers["ETag"] = f'"{plan.version}"'
    return plan


@router.patch("/{plan_id}", response_model=AmcPlanResponse, dependencies=[CAN_MANAGE])
async def set_amc_plan_status(
    plan_id: uuid.UUID,
    payload: AmcPlanStatusUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> AmcPlanResponse:
    """Retire or reactivate an AMC plan."""
    plan = await AmcPlanService.set_status(
        session=session, org_id=org_id, plan_id=plan_id, payload=payload, if_match=if_match
    )
    await session.commit()
    response.headers["ETag"] = f'"{plan.version}"'
    return plan
