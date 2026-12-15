"""
Client-admin deletion for task templates and project (work) templates (DEL-4).

Projects and tasks created from a deleted template keep all their data and have their
template link cleared. Recurring task rules tied to a deleted task template are deleted,
while tasks already spawned by them remain with `recurring_rule_id = NULL`.
"""

import uuid

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TaskTemplateNotFoundError, TemplateNotFoundError
from models.task import Task
from models.task_template import RecurringTaskRule, TaskTemplate
from models.work_unit import WorkUnit
from models.work_unit_template import WorkTemplate, WorkTemplateVersion, WorkUnitType
from schemas.deletion import DeletionImpact, ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor


async def _load_task_template_or_404(
    session: AsyncSession, org_id: uuid.UUID, template_id: uuid.UUID
) -> TaskTemplate:
    row = (
        await session.execute(
            select(TaskTemplate).where(TaskTemplate.id == template_id, TaskTemplate.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise TaskTemplateNotFoundError(str(template_id))
    return row


async def _load_work_template_or_404(
    session: AsyncSession, org_id: uuid.UUID, template_id: uuid.UUID
) -> WorkTemplate:
    row = (
        await session.execute(
            select(WorkTemplate).where(WorkTemplate.id == template_id, WorkTemplate.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise TemplateNotFoundError(str(template_id))
    return row


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def task_template_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
) -> DeletionImpact:
    tpl = await _load_task_template_or_404(session, org_id, template_id)
    rule_count = await _count(
        session,
        select(func.count())
        .select_from(RecurringTaskRule)
        .where(RecurringTaskRule.organization_id == org_id, RecurringTaskRule.template_id == tpl.id),
    )
    task_count = await _count(
        session,
        select(func.count())
        .select_from(Task)
        .where(Task.organization_id == org_id, Task.template_id == tpl.id),
    )

    deletes: list[ImpactRow] = []
    if rule_count > 0:
        deletes.append(ImpactRow(kind="recurring_rules", label="Recurring task rules", count=rule_count))

    unlinks: list[ImpactRow] = []
    if task_count > 0:
        unlinks.append(ImpactRow(kind="tasks", label="Tasks", count=task_count))

    return DeletionImpact(
        subject_type="task_template",
        subject_id=tpl.id,
        name=tpl.title_template,
        can_delete=True,
        blockers=[],
        deletes=deletes,
        unlinks=unlinks,
    )


async def delete_task_template(
    session: AsyncSession,
    actor: Actor,
    template_id: uuid.UUID,
) -> None:
    org_id = actor.organization_id
    tpl = await _load_task_template_or_404(session, org_id, template_id)

    rule_ids = (
        await session.execute(
            select(RecurringTaskRule.id).where(
                RecurringTaskRule.organization_id == org_id,
                RecurringTaskRule.template_id == tpl.id,
            )
        )
    ).scalars().all()
    task_count = await _count(
        session,
        select(func.count())
        .select_from(Task)
        .where(Task.organization_id == org_id, Task.template_id == tpl.id),
    )

    await session.execute(
        update(Task)
        .where(Task.organization_id == org_id, Task.template_id == tpl.id)
        .values(template_id=None)
    )
    if rule_ids:
        await session.execute(
            update(Task)
            .where(Task.organization_id == org_id, Task.recurring_rule_id.in_(rule_ids))
            .values(recurring_rule_id=None)
        )
        await session.execute(
            delete(RecurringTaskRule).where(
                RecurringTaskRule.organization_id == org_id,
                RecurringTaskRule.id.in_(rule_ids),
            )
        )
    await session.execute(
        delete(TaskTemplate).where(TaskTemplate.organization_id == org_id, TaskTemplate.id == tpl.id)
    )
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="task_template.deleted",
        action="delete",
        subject_type="task_template",
        subject_id=tpl.id,
        subject_label=tpl.title_template,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("recurring_rules", len(rule_ids), 0),
            ("unlinked_tasks", task_count, 0),
        ],
    )


async def work_template_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
) -> DeletionImpact:
    tpl = await _load_work_template_or_404(session, org_id, template_id)
    version_ids = (
        await session.execute(
            select(WorkTemplateVersion.id).where(WorkTemplateVersion.template_id == tpl.id)
        )
    ).scalars().all()

    project_count = 0
    if version_ids:
        project_count = await _count(
            session,
            select(func.count())
            .select_from(WorkUnit)
            .where(
                WorkUnit.organization_id == org_id,
                or_(
                    WorkUnit.template_version_id.in_(version_ids),
                    WorkUnit.installed_template_version_id.in_(version_ids),
                ),
            ),
        )

    deletes: list[ImpactRow] = []
    if version_ids:
        deletes.append(ImpactRow(kind="template_versions", label="Template versions", count=len(version_ids)))

    unlinks: list[ImpactRow] = []
    if project_count > 0:
        unlinks.append(ImpactRow(kind="projects", label="Projects", count=project_count))

    return DeletionImpact(
        subject_type="work_template",
        subject_id=tpl.id,
        name=tpl.name,
        can_delete=True,
        blockers=[],
        deletes=deletes,
        unlinks=unlinks,
    )


async def delete_work_template(
    session: AsyncSession,
    actor: Actor,
    template_id: uuid.UUID,
) -> None:
    org_id = actor.organization_id
    tpl = await _load_work_template_or_404(session, org_id, template_id)
    version_ids = (
        await session.execute(
            select(WorkTemplateVersion.id).where(WorkTemplateVersion.template_id == tpl.id)
        )
    ).scalars().all()

    project_count = 0
    if version_ids:
        project_count = await _count(
            session,
            select(func.count())
            .select_from(WorkUnit)
            .where(
                WorkUnit.organization_id == org_id,
                or_(
                    WorkUnit.template_version_id.in_(version_ids),
                    WorkUnit.installed_template_version_id.in_(version_ids),
                ),
            ),
        )
        await session.execute(
            update(WorkUnit)
            .where(WorkUnit.organization_id == org_id, WorkUnit.template_version_id.in_(version_ids))
            .values(template_version_id=None)
        )
        await session.execute(
            update(WorkUnit)
            .where(WorkUnit.organization_id == org_id, WorkUnit.installed_template_version_id.in_(version_ids))
            .values(installed_template_version_id=None)
        )

    await session.execute(
        update(WorkUnitType)
        .where(WorkUnitType.organization_id == org_id, WorkUnitType.default_template_code == tpl.code)
        .values(default_template_code=None)
    )
    if version_ids:
        await session.execute(
            delete(WorkTemplateVersion).where(WorkTemplateVersion.template_id == tpl.id)
        )
    await session.execute(
        delete(WorkTemplate).where(WorkTemplate.organization_id == org_id, WorkTemplate.id == tpl.id)
    )
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="work_template.deleted",
        action="delete",
        subject_type="work_template",
        subject_id=tpl.id,
        subject_label=tpl.name,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("template_versions", len(version_ids), 0),
            ("unlinked_projects", project_count, 0),
        ],
    )
