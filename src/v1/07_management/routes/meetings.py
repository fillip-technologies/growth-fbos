import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
import services.meeting_service as service
from dependencies import (
    CurrentActor,
    DatabaseSession,
    Names,
    require_any_permission,
    require_permission,
)
from schemas.common import PageResponse
from schemas.meeting import (
    AgendaSet,
    AttendeesSet,
    MeetingCancel,
    MeetingCreate,
    MeetingDetailResponse,
    MeetingKind,
    MeetingStatus,
    MeetingSummaryResponse,
    MeetingUpdate,
    MineFilter,
)

router = APIRouter(tags=["meetings"])

CAN_READ = Depends(require_any_permission(permissions.MEETING_READ, permissions.MEETING_MANAGE))
CAN_WRITE = Depends(require_permission(permissions.MEETING_WRITE))
CAN_EDIT = Depends(require_any_permission(permissions.MEETING_WRITE, permissions.MEETING_MANAGE))

Limit = Query(25, ge=1, le=100)


@router.get("/meetings", response_model=PageResponse[MeetingSummaryResponse], dependencies=[CAN_READ])
async def list_meetings(
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    status_: Optional[MeetingStatus] = Query(None, alias="status"),
    kind: Optional[MeetingKind] = Query(None),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    series_id: Optional[uuid.UUID] = Query(None),
    related_type: Optional[str] = Query(None),
    related_id: Optional[uuid.UUID] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    mine: Optional[MineFilter] = Query(None),
    limit: int = Limit,
    cursor: Optional[str] = Query(None),
) -> PageResponse[MeetingSummaryResponse]:
    return await service.list_meetings(
        session,
        actor,
        names,
        status=status_,
        kind=kind,
        from_=from_,
        to=to,
        q=q,
        series_id=series_id,
        related_type=related_type,
        related_id=related_id,
        client_id=client_id,
        mine=mine,
        limit=limit,
        cursor=cursor,
    )


@router.post("/meetings", response_model=MeetingDetailResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_meeting(
    payload: MeetingCreate, session: DatabaseSession, actor: CurrentActor, names: Names
) -> MeetingDetailResponse:
    meeting = await service.create_meeting(session, actor, payload, names)
    await session.commit()
    return meeting


@router.get("/meetings/{meeting_id}", response_model=MeetingDetailResponse, dependencies=[CAN_READ])
async def get_meeting(
    meeting_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, names: Names
) -> MeetingDetailResponse:
    meeting = await service.get_meeting_detail(session, actor, meeting_id, names)
    await session.commit()
    return meeting


@router.patch("/meetings/{meeting_id}", response_model=MeetingDetailResponse, dependencies=[CAN_EDIT])
async def update_meeting(
    meeting_id: uuid.UUID,
    payload: MeetingUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.update_meeting(session, actor, meeting_id, payload, names)
    await session.commit()
    return meeting


@router.post("/meetings/{meeting_id}/cancel", response_model=MeetingDetailResponse, dependencies=[CAN_EDIT])
async def cancel_meeting(
    meeting_id: uuid.UUID,
    payload: MeetingCancel,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.cancel_meeting(session, actor, meeting_id, payload, names)
    await session.commit()
    return meeting


@router.put("/meetings/{meeting_id}/attendees", response_model=MeetingDetailResponse, dependencies=[CAN_EDIT])
async def set_attendees(
    meeting_id: uuid.UUID,
    payload: AttendeesSet,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.set_attendees(session, actor, meeting_id, payload.attendees, names)
    await session.commit()
    return meeting


@router.put("/meetings/{meeting_id}/agenda", response_model=MeetingDetailResponse, dependencies=[CAN_EDIT])
async def set_agenda(
    meeting_id: uuid.UUID,
    payload: AgendaSet,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.set_agenda(session, actor, meeting_id, payload.items, names)
    await session.commit()
    return meeting
