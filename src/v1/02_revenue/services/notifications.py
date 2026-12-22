"""
What revenue tells people about, and in which words. Each function is called by a route
after its change is committed; the message goes out through `notification_client`.
"""

import logging
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import PeopleUnavailableError
from models.client import ClientContact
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
        [],
        roles={"owner": [lead.owner.id]},
        event_type="revenue.lead.assigned.v1",
        title=f"Lead {lead.code} assigned to you",
        body=f"{who} · assigned by {actor.name}",
        action_url=f"/leads/{lead.id}",
        subject_type="lead",
        subject_id=lead.id,
        data={"lead_name": who, "lead_code": lead.code, "lead_link": f"/leads/{lead.id}"},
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
        [],
        roles={"owner": [leads[0].owner.id]},
        event_type="revenue.lead.assigned.v1",
        title=f"{len(leads)} leads assigned to you",
        body=f"Assigned by {actor.name}",
        action_url="/leads?tab=mine",
        subject_type="lead",
        subject_id=leads[0].id,
        data={"lead_name": f"{len(leads)} leads", "lead_code": "", "lead_link": "/leads?tab=mine"},
    )


def customer_assigned(actor: Actor, client: ClientResponse) -> None:
    notification_client.notify(
        actor,
        [],
        roles={"owner": [client.owner.id]},
        event_type="revenue.client.assigned.v1",
        title=f"You now own customer {client.name}",
        body=f"{client.code} · assigned by {actor.name}",
        action_url=f"/customers/{client.id}",
        subject_type="client",
        subject_id=client.id,
        data={"customer_name": client.name, "customer_code": client.code, "customer_link": f"/customers/{client.id}"},
    )


async def quotation_approved(session: AsyncSession, actor: Actor, quotation: QuotationResponse) -> None:
    opportunity = await _opportunity_of(session, quotation)
    if opportunity is None:
        return
    notification_client.notify(
        actor,
        [],
        roles={"owner": [opportunity.owner_user_id]},
        event_type="revenue.quotation.approved.v1",
        title=f"Quotation {quotation.quote_no} approved",
        body=f"{actor.name} approved the discount. It can be sent to {quotation.client.name} now.",
        action_url=f"/quotations/{quotation.id}",
        subject_type="quotation",
        subject_id=quotation.id,
        data={"document_number": quotation.quote_no, "customer_name": quotation.client.name, "document_link": f"/quotations/{quotation.id}"},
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
        [],
        roles={"owner": recipients},
        event_type="revenue.quotation.sent_back.v1",
        title=f"Quotation {quotation.quote_no} sent back",
        body=f"{actor.name} sent it back: {reason}",
        action_url=f"/quotations/{quotation.id}",
        subject_type="quotation",
        subject_id=quotation.id,
        data={
            "document_number": quotation.quote_no, "customer_name": quotation.client.name, "feedback": reason,
            "document_link": f"/quotations/{quotation.id}",
        },
    )


async def deal_won(session: AsyncSession, actor: Actor, quotation: QuotationResponse) -> None:
    opportunity = await _opportunity_of(session, quotation)
    if opportunity is None:
        return
    notification_client.notify(
        actor,
        [],
        roles={"owner": [opportunity.owner_user_id]},
        event_type="revenue.opportunity.won.v1",
        title=f"Deal won: {opportunity.name}",
        body=f"{quotation.client.name} accepted quotation {quotation.quote_no}.",
        action_url=f"/opportunities/{opportunity.id}",
        subject_type="opportunity",
        subject_id=opportunity.id,
        urgency="high",
        send_if_nobody_named=True,  # the setting also tells the admins, whom communication names
        data={
            "customer_name": quotation.client.name, "opportunity_name": opportunity.name,
            "link": f"/opportunities/{opportunity.id}",
        },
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
        [],
        roles={"owner": recipients},
        event_type="revenue.billing_schedule.ready_to_bill.v1",
        title=f"Payment ready to bill: {contract_no}",
        body=f"{what} {payments} of {total:,.2f} {lines[0].amount.currency} can be invoiced now.",
        action_url=f"/contracts/{reached.contract_id}",
        subject_type="contract",
        subject_id=reached.contract_id,
        data={
            "contract_number": contract_no, "amount": f"{total:,.2f} {lines[0].amount.currency}",
            "payments": len(lines), "link": f"/contracts/{reached.contract_id}",
        },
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


PHONE = re.compile(r"^\+?[0-9][0-9 ()\-]{5,31}$")  # what communication accepts for a customer's phone
SENT_NOUNS = {"proposal": "Proposal", "quotation": "Quotation", "contract": "Contract"}


async def _who_got_it(session: AsyncSession, client_id: uuid.UUID, to: list[str]) -> dict[str, str | None]:
    """The first address the email went to, with the name and phone of the customer contact who has it."""
    if not to:
        return {}
    email = to[0].strip()
    contact = None
    try:
        contact = (await session.execute(
            select(ClientContact).where(ClientContact.client_id == client_id, func.lower(ClientContact.email) == email.lower())
        )).scalars().first()
    except SQLAlchemyError as exc:
        logger.warning("Customer contact for %s not loaded: %s", email, exc)
    phone = (contact.phone or "").strip() if contact else ""
    return {"email": email, "name": contact.name if contact else None, "phone": phone if PHONE.match(phone) else None}


async def customer_document_emailed(
    session: AsyncSession, actor: Actor, *, kind: str, record_id: uuid.UUID, number: str, title: str,
    client_id: uuid.UUID, client_name: str, opportunity_id: uuid.UUID | None, to: list[str],
) -> None:
    """
    After a proposal, quotation or contract was emailed from the Send email window (which sent the email
    itself, with its files): the event the organization's settings can send on other channels. Its
    customer is the contact the email went to. Nothing is sent on its own until a channel is switched on.
    """
    noun = SENT_NOUNS[kind]
    owner = None
    if opportunity_id is not None:
        try:
            opportunity = await session.get(Opportunity, opportunity_id)
            owner = opportunity.owner_user_id if opportunity else None
        except SQLAlchemyError as exc:
            logger.warning("Notification owner not loaded for opportunity %s: %s", opportunity_id, exc)
    customer = await _who_got_it(session, client_id, to)
    notification_client.notify(
        actor,
        [],
        roles={"owner": [owner]},
        customer=customer,
        event_type=f"revenue.{kind}.sent.v1",
        title=f"{noun} {number} sent",
        body=f"{title} · sent to {customer.get('name') or customer.get('email', 'the customer')} by {actor.name}",
        action_url=f"/opportunities/{opportunity_id}" if kind == "proposal" and opportunity_id else f"/{kind}s/{record_id}",
        subject_type=kind,
        subject_id=record_id,
        data={
            "customer_name": customer.get("name") or client_name, "document_number": number, "document_title": title,
            "document_link": "",  # the customer has no page to open: they have the email and its files
        },
    )
