"""Software development service (M7): sprints, requirements/backlog, Git PR links & environment releases."""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    DevReleaseNotFoundError,
    DevRequirementNotFoundError,
    DevSprintNotFoundError,
    InvalidStateTransitionError,
    PreconditionRequiredError,
    ValidationFailedError,
    VersionConflictError,
    WorkUnitNotFoundError,
)
from models.software_dev import DevRelease, DevRequirement, DevSprint
from models.work_unit import WorkUnit
from schemas.common import PageMeta, PageResponse
from schemas.software_dev import (
    AssignSprintInput,
    DevReleaseCreate,
    DevReleaseResponse,
    DevReleaseUpdate,
    DevRequirementCreate,
    DevRequirementResponse,
    DevRequirementUpdate,
    DevSprintCreate,
    DevSprintResponse,
    DevSprintUpdate,
    DevSummaryResponse,
    LinkPrInput,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _validate_pr_url(url: Optional[str]) -> Optional[str]:
    if url is None:
        return None
    cleaned = url.strip()
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ValidationFailedError("pr_url", "PR link must be an http:// or https:// URL.")
    return cleaned


async def _check_work_unit(session: AsyncSession, org_id: uuid.UUID, work_unit_id: Optional[uuid.UUID]) -> None:
    if work_unit_id is not None:
        found = (
            await session.execute(
                select(WorkUnit.id).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if found is None:
            raise WorkUnitNotFoundError(str(work_unit_id))


async def _get_sprint(session: AsyncSession, org_id: uuid.UUID, sprint_id: uuid.UUID) -> DevSprint:
    sprint = (
        await session.execute(
            select(DevSprint).where(DevSprint.id == sprint_id, DevSprint.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if sprint is None:
        raise DevSprintNotFoundError(str(sprint_id))
    return sprint


async def _get_requirement(session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID) -> DevRequirement:
    req = (
        await session.execute(
            select(DevRequirement).where(DevRequirement.id == req_id, DevRequirement.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if req is None:
        raise DevRequirementNotFoundError(str(req_id))
    return req


async def _get_release(session: AsyncSession, org_id: uuid.UUID, rel_id: uuid.UUID) -> DevRelease:
    rel = (
        await session.execute(
            select(DevRelease).where(DevRelease.id == rel_id, DevRelease.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if rel is None:
        raise DevReleaseNotFoundError(str(rel_id))
    return rel


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None or not if_match.strip():
        raise PreconditionRequiredError()
    cleaned = if_match.strip().strip('"')
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip('"')
    try:
        expected = int(cleaned)
    except ValueError as exc:
        raise VersionConflictError(current_version) from exc
    if expected != current_version:
        raise VersionConflictError(current_version)


async def _next_req_key(session: AsyncSession, org_id: uuid.UUID) -> str:
    prefix = "DEV-"
    existing = set(
        (
            await session.execute(
                select(DevRequirement.req_key).where(
                    DevRequirement.organization_id == org_id,
                    DevRequirement.req_key.like(f"{prefix}%"),
                )
            )
        ).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


# --- Summary ------------------------------------------------------------------


async def summary(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: Optional[uuid.UUID] = None
) -> DevSummaryResponse:
    req_q = select(DevRequirement).where(DevRequirement.organization_id == org_id)
    sp_q = select(DevSprint).where(DevSprint.organization_id == org_id)
    rel_q = select(DevRelease).where(DevRelease.organization_id == org_id)
    if work_unit_id is not None:
        req_q = req_q.where(DevRequirement.work_unit_id == work_unit_id)
        sp_q = sp_q.where(DevSprint.work_unit_id == work_unit_id)
        rel_q = rel_q.where(DevRelease.work_unit_id == work_unit_id)

    reqs = list((await session.execute(req_q)).scalars().all())
    sprints = list((await session.execute(sp_q)).scalars().all())
    releases = list((await session.execute(rel_q)).scalars().all())
    return DevSummaryResponse(
        total_requirements=len(reqs),
        backlog_count=sum(1 for r in reqs if r.status in {"backlog", "ready"}),
        in_progress_count=sum(1 for r in reqs if r.status in {"in_progress", "in_review"}),
        done_count=sum(1 for r in reqs if r.status == "done"),
        total_story_points=sum(r.story_points or 0 for r in reqs if r.status != "cancelled"),
        active_sprints=sum(1 for s in sprints if s.status == "active"),
        releases_count=len(releases),
        production_releases=sum(1 for r in releases if r.environment == "production" and r.status == "released"),
    )


# --- Sprints ------------------------------------------------------------------


async def list_sprints(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[DevSprintResponse]:
    q = select(DevSprint).where(DevSprint.organization_id == org_id)
    if work_unit_id is not None:
        q = q.where(DevSprint.work_unit_id == work_unit_id)
    if status is not None:
        q = q.where(DevSprint.status == status)
    rows = list((await session.execute(q.order_by(DevSprint.start_date.desc()).offset(offset).limit(limit + 1))).scalars().all())
    has_more = len(rows) > limit
    return PageResponse(
        data=[DevSprintResponse.model_validate(s) for s in rows[:limit]],
        page=PageMeta(has_more=has_more, limit=limit),
    )


async def create_sprint(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: DevSprintCreate
) -> DevSprintResponse:
    if data.end_date < data.start_date:
        raise ValidationFailedError("end_date", "Sprint end_date must be on or after start_date.")
    await _check_work_unit(session, org_id, data.work_unit_id)
    now = _now()
    sprint = DevSprint(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        name=data.name.strip(),
        goal=data.goal,
        start_date=data.start_date,
        end_date=data.end_date,
        status="planned",
        created_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(sprint)
    await session.flush()
    return DevSprintResponse.model_validate(sprint)


async def update_sprint(
    session: AsyncSession, org_id: uuid.UUID, sprint_id: uuid.UUID, data: DevSprintUpdate
) -> DevSprintResponse:
    sprint = await _get_sprint(session, org_id, sprint_id)
    if sprint.status in {"completed", "cancelled"}:
        raise InvalidStateTransitionError(sprint.status, "update")
    changes = data.model_dump(exclude_unset=True)
    new_start = changes.get("start_date", sprint.start_date)
    new_end = changes.get("end_date", sprint.end_date)
    if new_end < new_start:
        raise ValidationFailedError("end_date", "Sprint end_date must be on or after start_date.")
    for k, v in changes.items():
        setattr(sprint, k, v.strip() if k == "name" and v else v)
    sprint.updated_at = _now()
    await session.flush()
    return DevSprintResponse.model_validate(sprint)


async def start_sprint(session: AsyncSession, org_id: uuid.UUID, sprint_id: uuid.UUID) -> DevSprintResponse:
    sprint = await _get_sprint(session, org_id, sprint_id)
    if sprint.status != "planned":
        raise InvalidStateTransitionError(sprint.status, "start sprint")
    sprint.status = "active"
    sprint.updated_at = _now()
    await session.flush()
    return DevSprintResponse.model_validate(sprint)


async def complete_sprint(session: AsyncSession, org_id: uuid.UUID, sprint_id: uuid.UUID) -> DevSprintResponse:
    sprint = await _get_sprint(session, org_id, sprint_id)
    if sprint.status != "active":
        raise InvalidStateTransitionError(sprint.status, "complete sprint")
    reqs = (
        await session.execute(
            select(DevRequirement).where(
                DevRequirement.organization_id == org_id,
                DevRequirement.sprint_id == sprint.id,
            )
        )
    ).scalars().all()
    sprint.velocity_points = sum(r.story_points or 0 for r in reqs if r.status == "done")
    sprint.status = "completed"
    sprint.updated_at = _now()
    await session.flush()
    return DevSprintResponse.model_validate(sprint)


# --- Requirements & Backlog ---------------------------------------------------


async def list_requirements(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    work_unit_id: Optional[uuid.UUID] = None,
    sprint_id: Optional[uuid.UUID] = None,
    item_type: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[DevRequirementResponse]:
    query = select(DevRequirement).where(DevRequirement.organization_id == org_id)
    if work_unit_id is not None:
        query = query.where(DevRequirement.work_unit_id == work_unit_id)
    if sprint_id is not None:
        query = query.where(DevRequirement.sprint_id == sprint_id)
    if item_type is not None:
        query = query.where(DevRequirement.item_type == item_type)
    if status is not None:
        query = query.where(DevRequirement.status == status)
    if priority is not None:
        query = query.where(DevRequirement.priority == priority)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(DevRequirement.req_key.ilike(pat), DevRequirement.title.ilike(pat)))
    rows = list(
        (await session.execute(query.order_by(DevRequirement.created_at.desc()).offset(offset).limit(limit + 1)))
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    return PageResponse(
        data=[DevRequirementResponse.model_validate(r) for r in rows[:limit]],
        page=PageMeta(has_more=has_more, limit=limit),
    )


async def create_requirement(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: DevRequirementCreate
) -> DevRequirementResponse:
    await _check_work_unit(session, org_id, data.work_unit_id)
    if data.sprint_id is not None:
        await _get_sprint(session, org_id, data.sprint_id)
    pr_url = _validate_pr_url(data.pr_url)
    now = _now()
    req = DevRequirement(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        sprint_id=data.sprint_id,
        req_key=await _next_req_key(session, org_id),
        item_type=data.item_type,
        title=data.title.strip(),
        description=data.description,
        acceptance_criteria=data.acceptance_criteria,
        priority=data.priority,
        story_points=data.story_points,
        assignee_user_id=data.assignee_user_id,
        pr_url=pr_url,
        pr_status=data.pr_status,
        status="backlog",
        version=1,
        created_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(req)
    await session.flush()
    return DevRequirementResponse.model_validate(req)


async def get_requirement_response(session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID) -> DevRequirementResponse:
    return DevRequirementResponse.model_validate(await _get_requirement(session, org_id, req_id))


async def update_requirement(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID, data: DevRequirementUpdate, if_match: Optional[str]
) -> DevRequirementResponse:
    req = await _get_requirement(session, org_id, req_id)
    _check_if_match(if_match, req.version)
    changes = data.model_dump(exclude_unset=True)
    if "sprint_id" in changes and changes["sprint_id"] is not None:
        await _get_sprint(session, org_id, changes["sprint_id"])
    if "pr_url" in changes:
        changes["pr_url"] = _validate_pr_url(changes["pr_url"])
    for k, v in changes.items():
        setattr(req, k, v.strip() if k == "title" and v else v)
    req.version += 1
    req.updated_at = _now()
    await session.flush()
    return DevRequirementResponse.model_validate(req)


async def assign_sprint(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID, data: AssignSprintInput
) -> DevRequirementResponse:
    req = await _get_requirement(session, org_id, req_id)
    if data.sprint_id is not None:
        await _get_sprint(session, org_id, data.sprint_id)
        if req.status == "backlog":
            req.status = "ready"
    req.sprint_id = data.sprint_id
    req.version += 1
    req.updated_at = _now()
    await session.flush()
    return DevRequirementResponse.model_validate(req)


async def link_pr(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID, data: LinkPrInput
) -> DevRequirementResponse:
    req = await _get_requirement(session, org_id, req_id)
    req.pr_url = _validate_pr_url(data.pr_url)
    req.pr_status = data.pr_status
    if data.pr_status == "open" and req.status in {"backlog", "ready", "in_progress"}:
        req.status = "in_review"
    req.version += 1
    req.updated_at = _now()
    await session.flush()
    return DevRequirementResponse.model_validate(req)


# --- Releases & Environments --------------------------------------------------


async def list_releases(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    work_unit_id: Optional[uuid.UUID] = None,
    environment: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[DevReleaseResponse]:
    q = select(DevRelease).where(DevRelease.organization_id == org_id)
    if work_unit_id is not None:
        q = q.where(DevRelease.work_unit_id == work_unit_id)
    if environment is not None:
        q = q.where(DevRelease.environment == environment)
    if status is not None:
        q = q.where(DevRelease.status == status)
    rows = list((await session.execute(q.order_by(DevRelease.created_at.desc()).offset(offset).limit(limit + 1))).scalars().all())
    has_more = len(rows) > limit
    return PageResponse(
        data=[DevReleaseResponse.model_validate(r) for r in rows[:limit]],
        page=PageMeta(has_more=has_more, limit=limit),
    )


async def create_release(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: DevReleaseCreate
) -> DevReleaseResponse:
    await _check_work_unit(session, org_id, data.work_unit_id)
    if data.sprint_id is not None:
        await _get_sprint(session, org_id, data.sprint_id)
    links = [
        {"url": _validate_pr_url(item.url), "repo": item.repo, "pr_number": item.pr_number, "title": item.title}
        for item in data.pr_links
    ]
    now = _now()
    rel = DevRelease(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        sprint_id=data.sprint_id,
        version_tag=data.version_tag.strip(),
        environment=data.environment,
        release_notes=data.release_notes,
        pr_links=links,
        status="draft",
        created_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(rel)
    await session.flush()
    return DevReleaseResponse.model_validate(rel)


async def get_release_response(session: AsyncSession, org_id: uuid.UUID, rel_id: uuid.UUID) -> DevReleaseResponse:
    return DevReleaseResponse.model_validate(await _get_release(session, org_id, rel_id))


async def update_release(
    session: AsyncSession, org_id: uuid.UUID, rel_id: uuid.UUID, data: DevReleaseUpdate
) -> DevReleaseResponse:
    rel = await _get_release(session, org_id, rel_id)
    if rel.status in {"released", "rolled_back", "cancelled"}:
        raise InvalidStateTransitionError(rel.status, "update")
    changes = data.model_dump(exclude_unset=True)
    if "pr_links" in changes and changes["pr_links"] is not None:
        changes["pr_links"] = [
            {"url": _validate_pr_url(item["url"]), "repo": item.get("repo"), "pr_number": item.get("pr_number"), "title": item.get("title")}
            for item in changes["pr_links"]
        ]
    for k, v in changes.items():
        setattr(rel, k, v)
    rel.updated_at = _now()
    await session.flush()
    return DevReleaseResponse.model_validate(rel)


async def deploy_release(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, rel_id: uuid.UUID
) -> DevReleaseResponse:
    rel = await _get_release(session, org_id, rel_id)
    if rel.status not in {"draft", "candidate"}:
        raise InvalidStateTransitionError(rel.status, "deploy")
    now = _now()
    rel.status = "released"
    rel.deployed_by = actor_user_id
    rel.deployed_at = now
    rel.updated_at = now
    await session.flush()
    return DevReleaseResponse.model_validate(rel)


async def rollback_release(session: AsyncSession, org_id: uuid.UUID, rel_id: uuid.UUID) -> DevReleaseResponse:
    rel = await _get_release(session, org_id, rel_id)
    if rel.status != "released":
        raise InvalidStateTransitionError(rel.status, "rollback")
    rel.status = "rolled_back"
    rel.updated_at = _now()
    await session.flush()
    return DevReleaseResponse.model_validate(rel)
