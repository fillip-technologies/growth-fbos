"""Campaign launch and budget-increase approval helper via Control (AD-5)."""

from dataclasses import dataclass
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import RevenueServiceError
from finance import policies
from models.campaign import AdCampaign
from services.control_client import ControlClient, DecisionOutcome
from services.identity_client import Actor, IdentityClient

SUBJECT_TYPE = "revenue.ad_campaign"
REQUEST_TYPE = "campaign"


@dataclass(frozen=True)
class CampaignApprovals:
    control: ControlClient
    identity: IdentityClient
    actor: Actor


@dataclass(frozen=True)
class CampaignSnapshot:
    id: uuid.UUID
    campaign_no: str
    name: str
    currency: str
    owner_user_id: Optional[uuid.UUID]


def snapshot(campaign: AdCampaign) -> CampaignSnapshot:
    return CampaignSnapshot(
        id=campaign.id,
        campaign_no=campaign.campaign_no,
        name=campaign.name,
        currency=campaign.currency,
        owner_user_id=campaign.owner_user_id,
    )


async def approval_limit(session: AsyncSession, org_id: uuid.UUID) -> Optional[float]:
    settings = await policies.load_settings(session, org_id)
    return float(settings.ad_campaign_approval_limit) if settings.ad_campaign_approval_limit is not None else None


def needs_approval(
    target_budget: float,
    limit: Optional[float],
    approved_budget: Optional[float] = None,
) -> bool:
    if limit is None:
        return False
    if target_budget <= limit:
        return False
    if approved_budget is not None and target_budget <= approved_budget:
        return False
    return True


async def prefetch_unit_id(
    identity: IdentityClient,
    org_id: uuid.UUID,
    team_unit_id: Optional[uuid.UUID],
    owner_user_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    if team_unit_id is not None:
        return team_unit_id
    if owner_user_id is None:
        return None
    try:
        people = await identity.people(org_id, None, user_id=owner_user_id)
    except RevenueServiceError:
        return None
    return next((p.home_unit_id for p in people if p.id == owner_user_id), None)


async def raise_request(
    approvals: CampaignApprovals,
    campaign: CampaignSnapshot,
    *,
    target_budget: float,
    limit_amount: float,
    unit_id: Optional[uuid.UUID],
    submitter_id: uuid.UUID,
    subject_version: int,
) -> uuid.UUID:
    no_approve = sorted(
        {str(uid) for uid in (submitter_id, campaign.owner_user_id) if uid is not None}
    )
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=campaign.id,
        subject_version=str(subject_version),
        request_type=REQUEST_TYPE,
        title=f"Campaign {campaign.campaign_no} · {campaign.name}: {campaign.currency} {target_budget:,.2f}",
        context={
            "amount": target_budget,
            "budget_amount": target_budget,
            "limit_amount": limit_amount,
            "currency": campaign.currency,
            "unit_id": str(unit_id) if unit_id else None,
            "no_approve_user_ids": no_approve,
        },
    )
    return state.id


async def decide(
    approvals: CampaignApprovals,
    request_id: uuid.UUID,
    *,
    decision: str,
    subject_version: int,
    comment: Optional[str] = None,
) -> DecisionOutcome:
    return await approvals.control.decide(
        approvals.actor,
        request_id,
        decision=decision,
        subject_version=str(subject_version),
        comment=comment,
    )
