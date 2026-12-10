"""
The opportunity's stage follows its proposal and quotations: sending one moves it to
"proposal", the customer asking for changes to "negotiation", accepting a quotation to "won".
"""

from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client
from models.opportunity import Opportunity
from services.outbox_tasks import queue_linked_task

# The open stages, in the order a deal moves through them.
OPEN_STAGES = ("open", "qualification", "proposal", "negotiation")


async def advance(session: AsyncSession, opportunity_id: Optional[uuid.UUID], stage: str) -> None:
    """Moves the opportunity forward to `stage`, never back, and never once it is won or lost."""
    if not opportunity_id:
        return
    opp = await session.get(Opportunity, opportunity_id)
    if not opp or opp.status not in OPEN_STAGES or OPEN_STAGES.index(opp.status) >= OPEN_STAGES.index(stage):
        return
    opp.status = stage
    opp.version += 1
    if stage == "proposal":
        client = await session.get(Client, opp.client_id)
        client_name = client.name if client else opp.name
        queue_linked_task(
            session,
            opp.organization_id,
            aggregate_type="opportunity",
            aggregate_id=opp.id,
            link_key=f"revenue.opportunity:{opp.id}:proposal",
            event_key="revenue.opportunity.proposal",
            title=f"Prepare proposal for {client_name}",
            subject_type="revenue.opportunity",
            subject_id=opp.id,
            task_type_code="task",
            assignee_user_id=opp.owner_user_id,
            assignee_rule={"type": "record_owner"},
            due_in_days=2,
        )
