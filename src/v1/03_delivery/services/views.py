"""
What someone may see of tasks and projects: the one place that decides it.

Without the organization's `team_visibility` setting, as before: a read held only for one's
own records shows one's own tasks (assigned, to review, created) and projects (managed, on the
team, with a task in it); any other read shows the whole company.

With it on:
- a read held within units (identity's `unit_scopes`) shows the work those units own, plus
  one's own, plus (to read only) the work that came from those units and is with another team
  now (B8);
- everyone whose task read is limited (own records or units) also sees the unassigned tasks of
  the teams they belong to (identity's `member_unit_ids`): their team's queue, to take work from.

None means "everything": the read is held company-wide (or the caller is a client admin). Only a
limited read looks the setting up, so a company-wide reader's request costs no extra query.
"""
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import TeamMembersUnavailableError
from services.assignees import PeopleDirectory
from services.identity_client import Actor
from services.settings import team_visibility
from services.tasks import TaskView, reporting_line_user_ids
from services.work_units import ProjectView


async def task_view(
    session: AsyncSession,
    actor: Actor,
    people: Optional[PeopleDirectory] = None,
    *,
    reporting_ids: Optional[frozenset[uuid.UUID]] = None,
) -> Optional[TaskView]:
    own_only = actor.only_own(permissions.TASK_READ)
    units = actor.units_for(permissions.TASK_READ)
    if not own_only and units is None:
        return None if actor.is_superuser else TaskView(user_id=actor.user_id, company_wide=True)

    resolved_reporting = reporting_ids
    if resolved_reporting is None:
        if people is not None:
            try:
                resolved_reporting = await reporting_line_user_ids(people, actor.organization_id, actor.user_id)
            except TeamMembersUnavailableError:
                resolved_reporting = frozenset()
        else:
            resolved_reporting = frozenset()

    if not await team_visibility(session, actor.organization_id):
        if own_only:
            return TaskView(user_id=actor.user_id, reporting_user_ids=resolved_reporting)
        return TaskView(user_id=actor.user_id, company_wide=True) if not actor.is_superuser else None
    # A unit-limited reader also reads the work their units sent elsewhere (B8), and their reporting line (S6-4).
    return TaskView(
        user_id=actor.user_id,
        unit_ids=units or frozenset(),
        queue_unit_ids=actor.member_unit_ids,
        origin_unit_ids=units or frozenset(),
        reporting_user_ids=resolved_reporting,
    )


async def project_view(session: AsyncSession, actor: Actor) -> Optional[ProjectView]:
    own_only = actor.only_own(permissions.WORK_UNIT_READ)
    units = actor.units_for(permissions.WORK_UNIT_READ)
    if not own_only and units is None:
        return None
    if not await team_visibility(session, actor.organization_id):
        return ProjectView(user_id=actor.user_id) if own_only else None
    return ProjectView(user_id=actor.user_id, unit_ids=units or frozenset())
