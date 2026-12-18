"""Key account plans and periodic account reviews."""

from datetime import date
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    AccountPlanNotFoundError,
    AccountPlanVersionConflictError,
    ClientNotFoundError,
    DuplicateAccountPlanError,
    NotKeyAccountError,
    PermissionDeniedError,
)
from models.account_plan import AccountPlan, AccountReview
from models.client import Client
from schemas.account_plan import (
    AccountPlanCreate,
    AccountPlanResponse,
    AccountPlanUpdate,
    AccountReviewCreate,
    AccountReviewResponse,
)
from schemas.common import Money
from services.identity_client import Actor


async def _load_client(session: AsyncSession, org_id: uuid.UUID, client_id: uuid.UUID) -> Client:
    client = (
        await session.execute(select(Client).where(Client.id == client_id, Client.organization_id == org_id))
    ).scalars().first()
    if client is None:
        raise ClientNotFoundError(str(client_id))
    return client


async def _load_plan(session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID) -> AccountPlan:
    plan = (
        await session.execute(
            select(AccountPlan).where(AccountPlan.id == plan_id, AccountPlan.organization_id == org_id)
        )
    ).scalars().first()
    if plan is None:
        raise AccountPlanNotFoundError(str(plan_id))
    return plan


def _ensure_can_edit_account_plan(actor: Actor, client: Client) -> None:
    if actor.has(permissions.KEY_ACCOUNT_MANAGE):
        return
    responsible_user_id = client.account_manager_user_id or client.owner_user_id
    if actor.user_id == responsible_user_id:
        return
    raise PermissionDeniedError(permissions.KEY_ACCOUNT_MANAGE)


def _format_plan(plan: AccountPlan, reviews: list[AccountReview]) -> AccountPlanResponse:
    target = (
        Money(amount=float(plan.revenue_target_amount), currency=plan.revenue_target_currency or "INR")
        if plan.revenue_target_amount is not None
        else None
    )
    return AccountPlanResponse(
        id=plan.id,
        client_id=plan.client_id,
        period_label=plan.period_label,
        objectives=plan.objectives,
        revenue_target=target,
        opportunities_to_grow=plan.opportunities_to_grow,
        risks=plan.risks,
        relationship_notes=plan.relationship_notes,
        next_review_on=plan.next_review_on,
        status=plan.status,
        version=plan.version,
        created_by=plan.created_by,
        created_at=plan.created_at,
        updated_at=plan.updated_at,
        reviews=[AccountReviewResponse.model_validate(r) for r in reviews],
    )


async def list_account_plans(
    session: AsyncSession, org_id: uuid.UUID, client_id: uuid.UUID
) -> list[AccountPlanResponse]:
    await _load_client(session, org_id, client_id)
    plans = list(
        (
            await session.execute(
                select(AccountPlan)
                .where(AccountPlan.organization_id == org_id, AccountPlan.client_id == client_id)
                .order_by(AccountPlan.period_label.desc(), AccountPlan.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    if not plans:
        return []
    plan_ids = [p.id for p in plans]
    reviews = list(
        (
            await session.execute(
                select(AccountReview)
                .where(AccountReview.account_plan_id.in_(plan_ids))
                .order_by(AccountReview.reviewed_on.desc(), AccountReview.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    reviews_by_plan: dict[uuid.UUID, list[AccountReview]] = {}
    for review in reviews:
        reviews_by_plan.setdefault(review.account_plan_id, []).append(review)
    return [_format_plan(plan, reviews_by_plan.get(plan.id, [])) for plan in plans]


async def create_account_plan(
    session: AsyncSession, org_id: uuid.UUID, client_id: uuid.UUID, actor: Actor, payload: AccountPlanCreate
) -> AccountPlanResponse:
    client = await _load_client(session, org_id, client_id)
    _ensure_can_edit_account_plan(actor, client)
    if not client.is_key_account:
        raise NotKeyAccountError()

    existing = (
        await session.execute(
            select(AccountPlan.id).where(
                AccountPlan.client_id == client.id, AccountPlan.period_label == payload.period_label
            )
        )
    ).first()
    if existing:
        raise DuplicateAccountPlanError(payload.period_label)

    plan = AccountPlan(
        organization_id=org_id,
        client_id=client.id,
        period_label=payload.period_label,
        objectives=payload.objectives,
        revenue_target_amount=payload.revenue_target.amount if payload.revenue_target else None,
        revenue_target_currency=payload.revenue_target.currency if payload.revenue_target else None,
        opportunities_to_grow=payload.opportunities_to_grow,
        risks=payload.risks,
        relationship_notes=payload.relationship_notes,
        next_review_on=payload.next_review_on,
        status=payload.status,
        version=1,
        created_by=actor.user_id,
    )
    session.add(plan)
    await session.flush()
    return _format_plan(plan, [])


async def update_account_plan(
    session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID, actor: Actor, payload: AccountPlanUpdate
) -> AccountPlanResponse:
    plan = await _load_plan(session, org_id, plan_id)
    client = await _load_client(session, org_id, plan.client_id)
    _ensure_can_edit_account_plan(actor, client)
    if payload.version != plan.version:
        raise AccountPlanVersionConflictError(plan.version)

    changes = payload.model_dump(exclude_unset=True)
    changes.pop("version", None)
    if "revenue_target" in changes:
        target: Optional[dict] = changes.pop("revenue_target")
        if target is None:
            plan.revenue_target_amount = None
            plan.revenue_target_currency = None
        else:
            plan.revenue_target_amount = target["amount"]
            plan.revenue_target_currency = target["currency"]
    for field_name, value in changes.items():
        setattr(plan, field_name, value)
    plan.version += 1
    await session.flush()

    reviews = list(
        (
            await session.execute(
                select(AccountReview)
                .where(AccountReview.account_plan_id == plan.id)
                .order_by(AccountReview.reviewed_on.desc(), AccountReview.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return _format_plan(plan, reviews)


async def add_account_review(
    session: AsyncSession, org_id: uuid.UUID, plan_id: uuid.UUID, actor: Actor, payload: AccountReviewCreate
) -> AccountReviewResponse:
    plan = await _load_plan(session, org_id, plan_id)
    client = await _load_client(session, org_id, plan.client_id)
    _ensure_can_edit_account_plan(actor, client)

    review = AccountReview(
        organization_id=org_id,
        account_plan_id=plan.id,
        reviewed_on=payload.reviewed_on or date.today(),
        notes=payload.notes,
        reviewer_user_id=actor.user_id,
    )
    session.add(review)
    if payload.next_review_on is not None:
        plan.next_review_on = payload.next_review_on
        plan.version += 1
    await session.flush()
    return AccountReviewResponse.model_validate(review)
