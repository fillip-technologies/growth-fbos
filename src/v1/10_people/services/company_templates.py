"""
A company's own job description templates: written from scratch, copied from a built-in starter, or saved
from a job description. Those who write job descriptions keep them; a draft can start from one.
"""

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import JobDescriptionTemplateNotFoundError, ValidationFailedError
from models.job_description import CompanyJobDescriptionTemplate
from schemas.job_description import (
    JobDescriptionTemplate,
    JobDescriptionTemplateCreate,
    JobDescriptionTemplateUpdate,
    Requirement,
    Responsibility,
)
from services.identity_client import Actor
import services.job_descriptions as job_descriptions
from services.job_description_templates import get_template, list_templates
from services.management_client import ManagementClient

TEXT_FIELDS = ("title", "job_family", "job_level", "purpose", "working_conditions")


def _duties(items: list[Responsibility]) -> list[dict]:
    # A template's duties have no ids: each draft made from it gives them new ones.
    return [item.model_dump(mode="json", exclude={"id"}) for item in items]


def _requirements(items: list[Requirement]) -> list[dict]:
    return [item.model_dump(mode="json", exclude_none=True) for item in items]


def _clean(value: Optional[str]) -> Optional[str]:
    return (value or "").strip() or None


def to_response(row: CompanyJobDescriptionTemplate) -> JobDescriptionTemplate:
    return JobDescriptionTemplate(
        source="company",
        id=row.id,
        title=row.title,
        job_family=row.job_family,
        job_level=row.job_level,
        purpose=row.purpose,
        responsibilities=row.responsibilities or [],
        requirements=row.requirements or [],
        working_conditions=row.working_conditions,
        created_by=row.created_by,
        updated_at=row.updated_at,
    )


async def list_all(session: AsyncSession, organization_id: uuid.UUID) -> list[JobDescriptionTemplate]:
    """The company's own templates (by title), then the built-in starters."""
    rows = (
        await session.execute(
            select(CompanyJobDescriptionTemplate)
            .where(CompanyJobDescriptionTemplate.organization_id == organization_id)
            .order_by(CompanyJobDescriptionTemplate.title)
        )
    ).scalars().all()
    return [to_response(row) for row in rows] + list_templates()


async def get(session: AsyncSession, organization_id: uuid.UUID, template_id: uuid.UUID) -> CompanyJobDescriptionTemplate:
    row = (
        await session.execute(
            select(CompanyJobDescriptionTemplate).where(
                CompanyJobDescriptionTemplate.organization_id == organization_id,
                CompanyJobDescriptionTemplate.id == template_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise JobDescriptionTemplateNotFoundError()
    return row


async def _starting_point(session: AsyncSession, actor: Actor, data: JobDescriptionTemplateCreate) -> dict:
    """What a new template copies: a built-in starter, a job description version, or nothing."""
    if data.from_code and data.from_job_description_id:
        raise ValidationFailedError("from_code", "Start from a starter template or a job description, not both")
    if data.from_code:
        starter = get_template(data.from_code)
        if starter is None:
            raise ValidationFailedError("from_code", "No such starter job description")
        return {
            "title": starter.title, "job_family": starter.job_family, "job_level": starter.job_level,
            "purpose": starter.purpose, "responsibilities": _duties(starter.responsibilities),
            "requirements": _requirements(starter.requirements), "working_conditions": starter.working_conditions,
        }
    if data.from_job_description_id:
        jd = await job_descriptions.get_job_description(session, actor, data.from_job_description_id)
        profile = await job_descriptions.get_profile(session, actor.organization_id, jd.job_profile_id)
        return {
            "title": profile.title, "job_family": profile.job_family, "job_level": profile.job_level,
            "purpose": jd.purpose,
            "responsibilities": _duties([Responsibility.model_validate(r) for r in jd.responsibilities or []]),
            "requirements": _requirements([Requirement.model_validate(r) for r in jd.requirements or []]),
            "working_conditions": jd.working_conditions,
        }
    return {"responsibilities": [], "requirements": []}


async def create(
    session: AsyncSession,
    actor: Actor,
    data: JobDescriptionTemplateCreate,
    management: Optional[ManagementClient] = None,
) -> CompanyJobDescriptionTemplate:
    job_descriptions.require_write(actor)
    values = await _starting_point(session, actor, data)
    sent = data.model_fields_set
    for field in TEXT_FIELDS:
        if field in sent:
            values[field] = getattr(data, field)
    if "responsibilities" in sent and data.responsibilities is not None:
        values["responsibilities"] = _duties(data.responsibilities)
    if "requirements" in sent and data.requirements is not None:
        await job_descriptions.validate_requirement_skills(management, actor.organization_id, data.requirements)
        values["requirements"] = _requirements(data.requirements)
    elif values.get("requirements"):
        await job_descriptions.validate_requirement_skills(management, actor.organization_id, values["requirements"])
    title = _clean(values.get("title"))
    if title is None:
        raise ValidationFailedError("title", "Give the template a title")

    row = CompanyJobDescriptionTemplate(
        organization_id=actor.organization_id,
        title=title[:255],
        job_family=_clean(values.get("job_family")),
        job_level=_clean(values.get("job_level")),
        purpose=_clean(values.get("purpose")),
        responsibilities=values.get("responsibilities") or [],
        requirements=values.get("requirements") or [],
        working_conditions=_clean(values.get("working_conditions")),
        created_by=actor.user_id,
        updated_by=actor.user_id,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)  # the dates come from the database
    return row


async def update(
    session: AsyncSession,
    actor: Actor,
    template_id: uuid.UUID,
    data: JobDescriptionTemplateUpdate,
    management: Optional[ManagementClient] = None,
) -> CompanyJobDescriptionTemplate:
    job_descriptions.require_write(actor)
    row = await get(session, actor.organization_id, template_id)
    sent = data.model_fields_set
    if "title" in sent:
        title = _clean(data.title)
        if title is None:
            raise ValidationFailedError("title", "Give the template a title")
        row.title = title
    for field in ("job_family", "job_level", "purpose", "working_conditions"):
        if field in sent:
            setattr(row, field, _clean(getattr(data, field)))
    if "responsibilities" in sent:
        row.responsibilities = _duties(data.responsibilities or [])
    if "requirements" in sent:
        await job_descriptions.validate_requirement_skills(management, actor.organization_id, data.requirements or [])
        row.requirements = _requirements(data.requirements or [])
    row.updated_by = actor.user_id
    await session.flush()
    await session.refresh(row)
    return row


async def delete(session: AsyncSession, actor: Actor, template_id: uuid.UUID) -> None:
    """Drafts already started from it keep their copy."""
    job_descriptions.require_write(actor)
    row = await get(session, actor.organization_id, template_id)
    await session.delete(row)
    await session.flush()
