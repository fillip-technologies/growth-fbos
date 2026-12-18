import uuid

from fastapi import APIRouter, Depends, status

import permissions
from dependencies import CurrentActor, DatabaseSession, OrgId, require_permission
from schemas.account_plan import (
    AccountPlanCreate,
    AccountPlanResponse,
    AccountPlanUpdate,
    AccountReviewCreate,
    AccountReviewResponse,
)
import services.account_plan_service as service

router = APIRouter(tags=["account-plans"])

CAN_READ = Depends(require_permission(permissions.CLIENT_READ))
CAN_WRITE = Depends(require_permission(permissions.CLIENT_WRITE))


@router.get("/clients/{client_id}/account-plans", response_model=list[AccountPlanResponse], dependencies=[CAN_READ])
async def list_account_plans(
    client_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[AccountPlanResponse]:
    """List account plans for a customer, newest period first."""
    return await service.list_account_plans(session, org_id, client_id)


@router.post(
    "/clients/{client_id}/account-plans",
    response_model=AccountPlanResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_account_plan(
    client_id: uuid.UUID,
    payload: AccountPlanCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> AccountPlanResponse:
    """Create an account plan for a key account (account manager, owner, or key account manager)."""
    plan = await service.create_account_plan(session, org_id, client_id, actor, payload)
    await session.commit()
    return plan


@router.patch("/account-plans/{plan_id}", response_model=AccountPlanResponse, dependencies=[CAN_WRITE])
async def update_account_plan(
    plan_id: uuid.UUID,
    payload: AccountPlanUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> AccountPlanResponse:
    plan = await service.update_account_plan(session, org_id, plan_id, actor, payload)
    await session.commit()
    return plan


@router.post(
    "/account-plans/{plan_id}/reviews",
    response_model=AccountReviewResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_account_review(
    plan_id: uuid.UUID,
    payload: AccountReviewCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> AccountReviewResponse:
    review = await service.add_account_review(session, org_id, plan_id, actor, payload)
    await session.commit()
    return review
