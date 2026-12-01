"""
Maker-checker (B1): nobody checks work they did. On with the organization's `maker_checker`
setting (models/settings.py); off, anyone allowed to review passes any review, as before.

Who the makers are:
- A task reviewed on its own (POST /tasks/{id}/reviews): whoever is assigned it now and
  everyone it was assigned to before (task_assignments, role "assignee").
- A workflow task leaving a review stage: whoever did the work stages since the previous
  review: going back through the stages it left (newest first), the `performed_by` of each
  work stage, stopping at the first review stage reached after a work stage. Review stages
  right before the current one are passed over (two checks in a row check the same work).
  So someone who only checked an earlier, separate piece of work is not a maker.

The refusal applies to everyone alike: the named reviewer, a team lead, a manager, anyone
holding the review permission. There is no bypass.
"""
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_assignment import TaskAssignment
from models.workflow_instance import StageRun
from models.workflow_stage import Stage
from services.settings import maker_checker

REVIEW_CATEGORY = "in_review"


async def task_makers(session: AsyncSession, task: Task) -> set[uuid.UUID]:
    """Everyone who has been assigned the task, the current assignee included."""
    earlier = await session.execute(
        select(TaskAssignment.user_id).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.assignment_role == "assignee",
            TaskAssignment.user_id.is_not(None),
        )
    )
    makers = set(earlier.scalars().all())
    if task.assignee_user_id is not None:
        makers.add(task.assignee_user_id)
    return makers


async def stage_makers(session: AsyncSession, instance_id: uuid.UUID) -> set[uuid.UUID]:
    """Who did the work stages the instance's current review checks (see the module docstring)."""
    left = await session.execute(
        select(StageRun.performed_by, Stage.status_category)
        .join(Stage, Stage.id == StageRun.stage_id)
        .where(StageRun.instance_id == instance_id, StageRun.exited_at.is_not(None))
        .order_by(StageRun.exited_at.desc(), StageRun.entered_at.desc())
    )
    makers: set[uuid.UUID] = set()
    passed_work = False
    for performed_by, category in left.all():
        if category == REVIEW_CATEGORY:
            if passed_work:
                break
            continue
        passed_work = True
        if performed_by is not None:
            makers.add(performed_by)
    return makers


async def task_review_refusal(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task: Task
) -> Optional[str]:
    """Why `user_id` may not review the task as its checker; None when they may (or the setting is off)."""
    if not await maker_checker(session, org_id):
        return None
    if user_id in await task_makers(session, task):
        return MAKER_REFUSAL
    return None


async def stage_review_refusal(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, instance_id: uuid.UUID
) -> Optional[str]:
    """Why `user_id` may not move the task on from its review stage; None when they may (or the setting is off)."""
    if not await maker_checker(session, org_id):
        return None
    if user_id in await stage_makers(session, instance_id):
        return MAKER_REFUSAL
    return None


async def refuses_self_review(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Whether a team task's reviewer may not also be its assignee (the setting is on)."""
    return await maker_checker(session, org_id)


# The text the console shows (in blocked_reasons, and as the error's message).
MAKER_REFUSAL = "You did work on this task, so someone else must check it."
