"""
What revenue tells people about, and in which words. Each function is called by a route
after its change is committed; the message goes out through `notification_client`.
"""

import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import PeopleUnavailableError
from models.contract import Contract
from models.opportunity import Opportunity
import permissions
from schemas.billing import BillingMilestoneReached, BillingScheduleLineResponse
from schemas.client import ClientResponse
from schemas.lead import LeadResponse
from schemas.quotation import QuotationResponse
from services.identity_client import Actor, IdentityClient
from services.notification_client import notification_client
from services import quotation_events

logger = logging.getLogger("revenue.notifications")


def lead_assigned(actor: Actor, lead: LeadResponse) -> None:
    if lead.owner is None:
        return
    who = lead.company_name or lead.contact_name or "A new lead"
    notification_client.notify(
        actor,
        [lead.owner.id],
        event_type="revenue.lead.assigned.v1",
        title=f"Lead {lead.code} assigned to you",
        body=f"{who} · assigned by {actor.name}",
        action_url=f"/leads/{lead.id}",
        subject_type="lead",
        subject_id=lead.id,
    )


def leads_assigned(actor: Actor, leads: list[LeadResponse]) -> None:
    """Several leads given to one person at once: one notice, not one per lead."""
    if len(leads) == 1:
        lead_assigned(actor, leads[0])
        return
    if not leads or leads[0].owner is None:
        return
    notification_client.notify(
        actor,
        [leads[0].owner.id],
        event_type="revenue.lead.assigned.v1",
        title=f"{len(leads)} leads assigned to you",
        body=f"Assigned by {actor.name}",
        action_url="/leads?tab=mine",
        subject_type="lead",
        subject_id=leads[0].id,
    )


def customer_assigned(actor: Actor, client: ClientResponse) -> None:
    notification_client.notify(
        actor,
        [client.owner.id],
        event_type="revenue.client.assigned.v1",
        title=f"You now own customer {client.name}",
        body=f"{client.code} · assigned by {actor.name}",
        action_url=f"/customers/{client.id}",
        subject_type="client",
        subject_id=client.id,
    )


async def quotation_approved(session: AsyncSession, actor: Actor, quotation: QuotationResponse) -> None:
    opportunity = await _opportunity_of(session, quotation)
    if opportunity is None:
        return
    notification_client.notify(
        actor,
        [opportunity.owner_user_id],
        event_type="revenue.quotation.approved.v1",
        title=f"Quotation {quotation.quote_no} approved",
        body=f"{actor.name} approved the discount. It can be sent to {quotation.client.name} now.",
        action_url=f"/quotations/{quotation.id}",
        subject_type="quotation",
        subject_id=quotation.id,
    )


async def quotation_sent_back(session: AsyncSession, actor: Actor, quotation: QuotationResponse, reason: str) -> None:
    """The quotation's author (whoever submitted it, else the opportunity owner) hears why it came back."""
    opportunity = await _opportunity_of(session, quotation)
    submitter = await quotation_events.last_actor(session, quotation.id, "submitted")
    recipients = [uid for uid in {submitter or (opportunity.owner_user_id if opportunity else None)} if uid]
    if not recipients:
        return
    notification_client.notify(
        actor,
        recipients,
        event_type="revenue.quotation.sent_back.v1",
        title=f"Quotation {quotation.quote_no} sent back",
        body=f"{actor.name} sent it back: {reason}",
        action_url=f"/quotations/{quotation.id}",
        subject_type="quotation",
        subject_id=quotation.id,
    )


async def deal_won(session: AsyncSession, actor: Actor, quotation: QuotationResponse) -> None:
    opportunity = await _opportunity_of(session, quotation)
    if opportunity is None:
        return
    notification_client.notify(
        actor,
        [opportunity.owner_user_id],
        event_type="revenue.opportunity.won.v1",
        title=f"Deal won: {opportunity.name}",
        body=f"{quotation.client.name} accepted quotation {quotation.quote_no}.",
        action_url=f"/opportunities/{opportunity.id}",
        subject_type="opportunity",
        subject_id=opportunity.id,
        urgency="high",
    )


async def payments_ready_to_bill(
    session: AsyncSession,
    identity: IdentityClient,
    reached: BillingMilestoneReached,
    lines: list[BillingScheduleLineResponse],
) -> None:
    """Whoever looks after billing schedules hears that a project milestone made payments billable.
    Runs after the commit: identity or the database failing costs only the notification."""
    if not lines:
        return
    try:
        recipients = [person.id for person in await identity.people(reached.organization_id, permissions.BILLING_SCHEDULE_WRITE)]
    except PeopleUnavailableError:
        logger.warning("Notification skipped: identity couldn't name who bills contract %s", reached.contract_id)
        return
    try:
        contract = await session.get(Contract, reached.contract_id)
    except SQLAlchemyError as exc:
        logger.warning("Notification skipped: contract %s not loaded: %s", reached.contract_id, exc)
        return
    contract_no = contract.contract_no if contract else "a contract"
    what = (
        f"The project was completed on {reached.reached_on:%d %b %Y}."
        if reached.milestone_type == "on_completion"
        else f"Milestone {reached.milestone_code} was reached on {reached.reached_on:%d %b %Y}."
    )
    total = sum(line.amount.amount for line in lines)
    payments = "1 payment" if len(lines) == 1 else f"{len(lines)} payments"
    notification_client.send(
        reached.organization_id,
        recipients,
        event_type="revenue.billing_schedule.ready_to_bill.v1",
        title=f"Payment ready to bill: {contract_no}",
        body=f"{what} {payments} of {total:,.2f} {lines[0].amount.currency} can be invoiced now.",
        action_url=f"/contracts/{reached.contract_id}",
        subject_type="contract",
        subject_id=reached.contract_id,
    )


async def _opportunity_of(session: AsyncSession, quotation: QuotationResponse) -> Opportunity | None:
    """The quotation's opportunity (whose owner hears about it). Runs after the commit, so
    a failed lookup only costs the notification, never the request."""
    if quotation.opportunity_id is None:
        return None
    try:
        return await session.get(Opportunity, quotation.opportunity_id)
    except SQLAlchemyError as exc:
        logger.warning("Notification skipped: opportunity %s not loaded: %s", quotation.opportunity_id, exc)
        return None
