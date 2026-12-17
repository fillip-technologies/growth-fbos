"""Business logic for project stakeholders (J2) and lessons learned (J3)."""

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    LessonNotFoundError,
    PermissionDeniedError,
    StakeholderNotFoundError,
    ValidationFailedError,
    WorkUnitNotFoundError,
)
from models.stakeholder_lesson import WorkUnitLesson, WorkUnitStakeholder
from models.work_unit import WorkUnit
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.stakeholder_lesson import (
    LessonCreate,
    LessonResponse,
    LessonUpdate,
    StakeholderCreate,
    StakeholderResponse,
    StakeholderUpdate,
)
from services.identity_client import Actor
from services.names import UserNamer
from services.pagination import paginate
from services.refs import user_ref
from services.views import project_view
from services.work_units import ensure_work_unit_visible, visible_work_units

INFLUENCE_RANK = {"high": 0, "medium": 1, "low": 2}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _get_work_unit(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> WorkUnit:
    wu = (
        await session.execute(select(WorkUnit).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id))
    ).scalar_one_or_none()
    if wu is None:
        raise WorkUnitNotFoundError(str(work_unit_id))
    return wu


async def _ensure_project_visible(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, work_unit_id: uuid.UUID
) -> WorkUnit:
    view = await project_view(session, actor)
    if view is not None:
        await ensure_work_unit_visible(session, org_id, work_unit_id, view)
    return await _get_work_unit(session, org_id, work_unit_id)


def _to_stakeholder_response(row: WorkUnitStakeholder) -> StakeholderResponse:
    return StakeholderResponse(
        id=row.id,
        work_unit_id=row.work_unit_id,
        user_id=row.user_id,
        user=user_ref(row.user_id),
        client_contact_id=row.client_contact_id,
        name=row.name,
        organisation=row.organisation,
        email=row.email,
        phone=row.phone,
        role=row.role,
        influence=row.influence,
        interest=row.interest,
        how_to_keep_informed=row.how_to_keep_informed,
        cadence=row.cadence,
        notes=row.notes,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_lesson_response(row: WorkUnitLesson, work_unit_code: str, work_unit_name: str) -> LessonResponse:
    return LessonResponse(
        id=row.id,
        work_unit_id=row.work_unit_id,
        work_unit_code=work_unit_code,
        work_unit_name=work_unit_name,
        title=row.title,
        what_happened=row.what_happened,
        what_to_do_next_time=row.what_to_do_next_time,
        category=row.category,
        kind=row.kind,
        tags=list(row.tags or []),
        author=user_ref(row.author_user_id),
        recorded_at=row.recorded_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _stakeholder_sort_key(item: StakeholderResponse) -> tuple[int, str, str]:
    display = (item.user.name if item.user and item.user.name else item.name) or ""
    return (INFLUENCE_RANK.get(item.influence, 99), display.lower(), str(item.id))


async def list_stakeholders(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, names: UserNamer
) -> list[StakeholderResponse]:
    await _get_work_unit(session, org_id, work_unit_id)
    rows = list(
        (
            await session.execute(
                select(WorkUnitStakeholder).where(
                    WorkUnitStakeholder.organization_id == org_id,
                    WorkUnitStakeholder.work_unit_id == work_unit_id,
                )
            )
        )
        .scalars()
        .all()
    )
    items = [_to_stakeholder_response(row) for row in rows]
    await names(items)
    items.sort(key=_stakeholder_sort_key)
    return items


async def create_stakeholder(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    data: StakeholderCreate,
) -> StakeholderResponse:
    await _get_work_unit(session, org_id, work_unit_id)
    row = WorkUnitStakeholder(
        organization_id=org_id,
        work_unit_id=work_unit_id,
        user_id=data.user_id,
        client_contact_id=data.client_contact_id,
        name=data.name,
        organisation=data.organisation,
        email=data.email,
        phone=data.phone,
        role=data.role,
        influence=data.influence,
        interest=data.interest,
        how_to_keep_informed=data.how_to_keep_informed,
        cadence=data.cadence,
        notes=data.notes,
        created_by=user_id,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return _to_stakeholder_response(row)


async def _get_stakeholder(session: AsyncSession, org_id: uuid.UUID, stakeholder_id: uuid.UUID) -> WorkUnitStakeholder:
    row = (
        await session.execute(
            select(WorkUnitStakeholder).where(
                WorkUnitStakeholder.id == stakeholder_id,
                WorkUnitStakeholder.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise StakeholderNotFoundError(str(stakeholder_id))
    return row


async def update_stakeholder(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    stakeholder_id: uuid.UUID,
    data: StakeholderUpdate,
) -> StakeholderResponse:
    row = await _get_stakeholder(session, org_id, stakeholder_id)
    await _ensure_project_visible(session, org_id, actor, row.work_unit_id)

    changes = data.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(row, field, value)

    if (row.user_id is not None) == (row.name is not None):
        raise ValidationFailedError("user_id", "Provide either user_id or name, never both or neither.")

    row.updated_at = _utcnow()
    await session.flush()
    await session.refresh(row)
    return _to_stakeholder_response(row)


async def delete_stakeholder(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    stakeholder_id: uuid.UUID,
) -> None:
    row = await _get_stakeholder(session, org_id, stakeholder_id)
    await _ensure_project_visible(session, org_id, actor, row.work_unit_id)
    await session.delete(row)
    await session.flush()


def build_lesson_row(
    org_id: uuid.UUID,
    author_user_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    data: LessonCreate,
    recorded_at: Optional[datetime] = None,
) -> WorkUnitLesson:
    now = recorded_at or _utcnow()
    return WorkUnitLesson(
        organization_id=org_id,
        work_unit_id=work_unit_id,
        title=data.title,
        what_happened=data.what_happened,
        what_to_do_next_time=data.what_to_do_next_time,
        category=data.category,
        kind=data.kind,
        tags=list(data.tags),
        author_user_id=author_user_id,
        recorded_at=now,
    )


async def list_work_unit_lessons(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID
) -> list[LessonResponse]:
    wu = await _get_work_unit(session, org_id, work_unit_id)
    rows = list(
        (
            await session.execute(
                select(WorkUnitLesson)
                .where(
                    WorkUnitLesson.organization_id == org_id,
                    WorkUnitLesson.work_unit_id == work_unit_id,
                )
                .order_by(WorkUnitLesson.recorded_at.desc(), WorkUnitLesson.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_to_lesson_response(row, wu.code, wu.name) for row in rows]


async def create_lesson(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    data: LessonCreate,
) -> LessonResponse:
    wu = await _get_work_unit(session, org_id, work_unit_id)
    row = build_lesson_row(org_id, user_id, work_unit_id, data)
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return _to_lesson_response(row, wu.code, wu.name)


async def _get_lesson(session: AsyncSession, org_id: uuid.UUID, lesson_id: uuid.UUID) -> WorkUnitLesson:
    row = (
        await session.execute(
            select(WorkUnitLesson).where(WorkUnitLesson.id == lesson_id, WorkUnitLesson.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LessonNotFoundError(str(lesson_id))
    return row


def _require_lesson_editor(work_unit: WorkUnit, lesson: WorkUnitLesson, actor: Actor) -> None:
    if lesson.author_user_id != actor.user_id and work_unit.manager_user_id != actor.user_id:
        raise PermissionDeniedError(permissions.WORK_UNIT_WRITE)


async def update_lesson(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    lesson_id: uuid.UUID,
    data: LessonUpdate,
) -> LessonResponse:
    row = await _get_lesson(session, org_id, lesson_id)
    wu = await _ensure_project_visible(session, org_id, actor, row.work_unit_id)
    _require_lesson_editor(wu, row, actor)

    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    row.updated_at = _utcnow()
    await session.flush()
    await session.refresh(row)
    return _to_lesson_response(row, wu.code, wu.name)


async def delete_lesson(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    lesson_id: uuid.UUID,
) -> None:
    row = await _get_lesson(session, org_id, lesson_id)
    wu = await _ensure_project_visible(session, org_id, actor, row.work_unit_id)
    _require_lesson_editor(wu, row, actor)
    await session.delete(row)
    await session.flush()


async def list_lessons_library(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    *,
    q: Optional[str] = None,
    category: Optional[str] = None,
    kind: Optional[str] = None,
    tag: Optional[str] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[LessonResponse]:
    query = (
        select(WorkUnitLesson)
        .join(WorkUnit, WorkUnitLesson.work_unit_id == WorkUnit.id)
        .where(
            WorkUnitLesson.organization_id == org_id,
            WorkUnit.organization_id == org_id,
        )
    )
    view = await project_view(session, actor)
    if view is not None:
        query = query.where(visible_work_units(org_id, view))

    if work_unit_id is not None:
        query = query.where(WorkUnitLesson.work_unit_id == work_unit_id)
    if category is not None:
        query = query.where(WorkUnitLesson.category == category)
    if kind is not None:
        query = query.where(WorkUnitLesson.kind == kind)

    q_lower = q.strip().lower() if q and q.strip() else None
    if q_lower:
        pat = f"%{q_lower}%"
        query = query.where(
            or_(
                WorkUnitLesson.title.ilike(pat),
                WorkUnitLesson.what_happened.ilike(pat),
                WorkUnitLesson.what_to_do_next_time.ilike(pat),
            )
        )

    tag_lower = tag.strip().lower() if tag and tag.strip() else None
    if tag_lower:
        # Narrow in SQL first so we only check exact tag membership across candidate rows.
        query = query.where(cast(WorkUnitLesson.tags, String).ilike(f"%{tag_lower}%"))
        candidates = list(
            (await session.execute(query.order_by(WorkUnitLesson.recorded_at.desc(), WorkUnitLesson.id.desc())))
            .scalars()
            .all()
        )
        filtered = [r for r in candidates if any(str(t).strip().lower() == tag_lower for t in (r.tags or []))]
        offset = 0
        if cursor:
            raw_offset = decode_cursor(cursor).get("offset")
            if not isinstance(raw_offset, int) or raw_offset < 0:
                raise ValidationFailedError("cursor", "Unknown cursor: start again from the first page")
            offset = raw_offset
        rows = filtered[offset : offset + limit]
        has_more = len(filtered) > offset + limit
        next_cursor = encode_cursor({"offset": offset + limit}) if has_more else None
        page_meta = PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit)
    else:
        rows, page_meta = await paginate(
            session,
            query,
            WorkUnitLesson,
            limit,
            cursor,
            order_by=WorkUnitLesson.recorded_at,
            descending=True,
        )

    wu_map: dict[uuid.UUID, tuple[str, str]] = {}
    wu_ids = {row.work_unit_id for row in rows}
    if wu_ids:
        wu_rows = (
            await session.execute(select(WorkUnit.id, WorkUnit.code, WorkUnit.name).where(WorkUnit.id.in_(wu_ids)))
        ).all()
        wu_map = {wu_id: (code, name) for wu_id, code, name in wu_rows}

    items = [
        _to_lesson_response(row, *wu_map.get(row.work_unit_id, ("", "")))
        for row in rows
    ]
    return PageResponse(data=items, page=page_meta)
