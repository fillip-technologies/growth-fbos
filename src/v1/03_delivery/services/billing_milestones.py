"""
Payments ready to bill, for organizations with the `billing_milestones` setting on: when a billing
milestone of a project made from a contract is accepted, or such a project is completed, revenue is
told, and it marks the contract's matching planned payments ready to bill. The row goes out through
the outbox (to revenue's /internal/billing-milestones/reached, services/outbox_worker.py), so it is
sent exactly when the change is committed, and retried until revenue takes it.

Only acceptance and completion send: a milestone the project import creates already completed does
not, and reopening a milestone undoes nothing (billing can put the payment back to planned).
"""
from datetime import date
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from models.delivery import Milestone
from models.outbox import OutboxEvent
from models.work_unit import WorkUnit
from services.settings import billing_milestones

BILLING_MILESTONE_REACHED = "delivery.billing_milestone.reached.v1"
MILESTONE, ON_COMPLETION = "milestone", "on_completion"


async def _project_of(session: AsyncSession, work_unit: WorkUnit) -> WorkUnit:
    """The project a workstream belongs to; a project is its own."""
    if work_unit.parent_work_unit_id is None:
        return work_unit
    parent = await session.get(WorkUnit, work_unit.parent_work_unit_id)
    return parent or work_unit


async def _send(
    session: AsyncSession, project: WorkUnit, milestone_type: str, milestone_code: Optional[str], reached_on: date
) -> None:
    if project.contract_id is None:
        return
    if not await billing_milestones(session, project.organization_id):
        return
    session.add(
        OutboxEvent(
            organization_id=project.organization_id,
            destination="revenue",
            event_type=BILLING_MILESTONE_REACHED,
            payload={
                "contract_id": str(project.contract_id),
                "work_unit_id": str(project.id),
                "milestone_code": milestone_code,
                "milestone_type": milestone_type,
                "reached_on": reached_on.isoformat(),
            },
        )
    )


async def milestone_reached(session: AsyncSession, milestone: Milestone) -> None:
    """A milestone just accepted (completed, or accepted by the client): its payment is due if it bills."""
    if not milestone.is_billing_milestone or milestone.actual_date is None:
        return
    work_unit = await session.get(WorkUnit, milestone.work_unit_id)
    if work_unit is None:
        return
    await _send(session, await _project_of(session, work_unit), MILESTONE, milestone.code, milestone.actual_date)


async def project_completed(session: AsyncSession, project: WorkUnit, completed_on: date) -> None:
    """A project just completed: its contract's payment on completion is due."""
    if project.parent_work_unit_id is not None:
        return
    await _send(session, project, ON_COMPLETION, None, completed_on)
