"""
A quotation's discount approval, through the control service (gap plan C4.4; decisions A2-A4, A10,
A11, A13).

- A quotation waits when its discount is over the organization's limit
  (`finance_settings.quotation_approval_discount_pct`, default 10%).
- Submitting it raises a control request with the discount, the opportunity owner's unit (control
  sends it to that unit's head up to 20%, to the sales pool above), and the people who may not approve
  it: the submitter and the opportunity owner.
- Approving or sending back is decided on revenue's own screen and recorded in control. The quotation
  changes only when control says the request is finished, so a two-step policy needs both steps.
- A quotation that waited before control approved quotations (its request id was never control's)
  gets its request raised the first time someone decides it.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import RevenueServiceError
from finance import policies
from models.opportunity import Opportunity
from models.quotation import Quotation
from services import quotation_events
from services.control_client import ControlClient, DecisionOutcome
from services.identity_client import Actor, IdentityClient

SUBJECT_TYPE = "revenue.quotation"
REQUEST_TYPE = "discount"


@dataclass(frozen=True)
class QuotationApprovals:
    """What deciding a quotation's discount needs: control, identity (the owner's unit) and who is acting."""

    control: ControlClient
    identity: IdentityClient
    actor: Actor


def discount_pct(quote: Quotation) -> float:
    subtotal = float(quote.subtotal or 0)
    return round(float(quote.discount_total or 0) / subtotal * 100.0, 2) if subtotal > 0 else 0.0


async def discount_limit(session: AsyncSession, org_id: uuid.UUID) -> float:
    settings = await policies.load_settings(session, org_id)
    return float(settings.quotation_approval_discount_pct or Decimal("10"))


async def needs_approval(session: AsyncSession, org_id: uuid.UUID, quote: Quotation) -> bool:
    return discount_pct(quote) > await discount_limit(session, org_id)


async def _owner_and_unit(session: AsyncSession, approvals: QuotationApprovals, quote: Quotation) -> tuple[Optional[uuid.UUID], Optional[uuid.UUID]]:
    if not quote.opportunity_id:
        return None, None
    opportunity = await session.get(Opportunity, quote.opportunity_id)
    if opportunity is None:
        return None, None
    owner = opportunity.owner_user_id
    try:
        people = await approvals.identity.people(approvals.actor.organization_id, None, user_id=owner)
    except RevenueServiceError:
        people = []  # no unit: control's policy falls back to the sales pool
    unit_id = next((p.home_unit_id for p in people if p.id == owner), None)
    return owner, unit_id


async def raise_request(
    session: AsyncSession, approvals: QuotationApprovals, quote: Quotation, submitter: Optional[uuid.UUID],
    subject_version: Optional[int] = None,
) -> uuid.UUID:
    """Raise the control request for the quotation (at `subject_version`, else its current version). Returns its id."""
    owner, unit_id = await _owner_and_unit(session, approvals, quote)
    no_approve = sorted({str(uid) for uid in (submitter, owner) if uid})
    pct = discount_pct(quote)
    state = await approvals.control.raise_request(
        approvals.actor,
        subject_type=SUBJECT_TYPE,
        subject_id=quote.id,
        subject_version=str(subject_version if subject_version is not None else quote.version),
        request_type=REQUEST_TYPE,
        title=f"Quotation {quotation_events.label(quote)}: {pct:g}% discount",
        context={
            "discount_pct": pct,
            "amount": float(quote.grand_total or 0),
            "currency": quote.currency,
            "unit_id": str(unit_id) if unit_id else None,
            "no_approve_user_ids": no_approve,
        },
    )
    return state.id


async def decide(
    session: AsyncSession, approvals: QuotationApprovals, quote: Quotation, decision: str, comment: Optional[str] = None
) -> DecisionOutcome:
    """Record the decision in control; raises a request first for a quotation that waited before control did."""
    request_id = quote.approved_request_id
    if request_id is not None:
        try:
            return await approvals.control.decide(
                approvals.actor, request_id, decision=decision, subject_version=str(quote.version), comment=comment
            )
        except RevenueServiceError as exc:
            if exc.status_code != 404:
                raise
    submitter = await quotation_events.last_actor(session, quote.id, "submitted")
    quote.approved_request_id = await raise_request(session, approvals, quote, submitter)
    return await approvals.control.decide(
        approvals.actor, quote.approved_request_id, decision=decision, subject_version=str(quote.version), comment=comment
    )
