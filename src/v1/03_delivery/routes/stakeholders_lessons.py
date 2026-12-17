import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response, status

import permissions
from dependencies import CurrentActor, DatabaseSession, NameUsers, OrgId, UserId, require_permission
from routes.work_units import IN_VIEW
from schemas.common import PageResponse
from schemas.stakeholder_lesson import (
    LessonCategory,
    LessonCreate,
    LessonKind,
    LessonResponse,
    LessonUpdate,
    StakeholderCreate,
    StakeholderResponse,
    StakeholderUpdate,
)
from services import stakeholder_lesson_service as service

router = APIRouter(tags=["stakeholders-and-lessons"])

CAN_READ = Depends(require_permission(permissions.WORK_UNIT_READ))
CAN_WRITE = Depends(require_permission(permissions.WORK_UNIT_WRITE))


@router.get(
    "/work-units/{work_unit_id}/stakeholders",
    response_model=list[StakeholderResponse],
    dependencies=[CAN_READ, IN_VIEW],
)
async def list_stakeholders(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[StakeholderResponse]:
    """List stakeholders on a project, highest influence then name first."""
    return await service.list_stakeholders(session, org_id, work_unit_id, names)


@router.post(
    "/work-units/{work_unit_id}/stakeholders",
    response_model=StakeholderResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, IN_VIEW],
)
async def create_stakeholder(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: StakeholderCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> StakeholderResponse:
    """Add an internal user or external stakeholder to a project."""
    item = await service.create_stakeholder(session, org_id, user_id, work_unit_id, payload)
    await session.commit()
    return await names(item)


@router.patch(
    "/stakeholders/{stakeholder_id}",
    response_model=StakeholderResponse,
    dependencies=[CAN_WRITE],
)
async def update_stakeholder(
    names: NameUsers,
    stakeholder_id: uuid.UUID,
    payload: StakeholderUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> StakeholderResponse:
    """Update a project stakeholder (checks the project is in the caller's view)."""
    item = await service.update_stakeholder(session, org_id, actor, stakeholder_id, payload)
    await session.commit()
    return await names(item)


@router.delete(
    "/stakeholders/{stakeholder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
)
async def delete_stakeholder(
    stakeholder_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> Response:
    """Remove a project stakeholder (checks the project is in the caller's view)."""
    await service.delete_stakeholder(session, org_id, actor, stakeholder_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/work-units/{work_unit_id}/lessons",
    response_model=list[LessonResponse],
    dependencies=[CAN_READ, IN_VIEW],
)
async def list_work_unit_lessons(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[LessonResponse]:
    """List lessons learned for a project, newest first."""
    return await names(await service.list_work_unit_lessons(session, org_id, work_unit_id))


@router.post(
    "/work-units/{work_unit_id}/lessons",
    response_model=LessonResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, IN_VIEW],
)
async def create_lesson(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: LessonCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> LessonResponse:
    """Record a lesson learned on a project."""
    item = await service.create_lesson(session, org_id, user_id, work_unit_id, payload)
    await session.commit()
    return await names(item)


@router.patch(
    "/lessons/{lesson_id}",
    response_model=LessonResponse,
    dependencies=[CAN_WRITE],
)
async def update_lesson(
    names: NameUsers,
    lesson_id: uuid.UUID,
    payload: LessonUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> LessonResponse:
    """Update a lesson learned (author or project manager only)."""
    item = await service.update_lesson(session, org_id, actor, lesson_id, payload)
    await session.commit()
    return await names(item)


@router.delete(
    "/lessons/{lesson_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
)
async def delete_lesson(
    lesson_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> Response:
    """Delete a lesson learned (author or project manager only)."""
    await service.delete_lesson(session, org_id, actor, lesson_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/lessons",
    response_model=PageResponse[LessonResponse],
    dependencies=[CAN_READ],
)
async def list_lessons_library(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    q: Optional[str] = Query(None),
    category: Optional[LessonCategory] = Query(None),
    kind: Optional[LessonKind] = Query(None),
    tag: Optional[str] = Query(None),
    work_unit_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[LessonResponse]:
    """Browse lessons learned across all projects the caller may see."""
    page = await service.list_lessons_library(
        session,
        org_id,
        actor,
        q=q,
        category=category,
        kind=kind,
        tag=tag,
        work_unit_id=work_unit_id,
        limit=limit,
        cursor=cursor,
    )
    return await names(page)
