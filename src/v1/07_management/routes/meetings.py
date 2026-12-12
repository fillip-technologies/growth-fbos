import uuid
from typing import Optional

from fastapi import APIRouter, Body, Depends, Query, Response, status

import permissions
import services.meeting_service as service
from dependencies import (
    Communication,
    CurrentActor,
    DatabaseSession,
    Delivery,
    Documents,
    Identity,
    Names,
    RevenueActivities,
    require_any_permission,
    require_permission,
)
from schemas.common import ListResponse, PageResponse
from schemas.meeting import (
    ActionItemCreate,
    ActionItemOwnerUpdate,
    ActionItemUpdate,
    ActionStatus,
    AgendaSet,
    AttendanceItem,
    AttendeesSet,
    DecisionCreate,
    DecisionUpdate,
    MeetingActionItemResponse,
    MeetingActionItemSummaryResponse,
    MeetingCancel,
    MeetingCreate,
    MeetingDecisionResponse,
    MeetingDetailResponse,
    MeetingKind,
    MeetingPersonResponse,
    MeetingSeriesCreate,
    MeetingSeriesCreateResponse,
    MeetingSeriesNextInput,
    MeetingSeriesResponse,
    MeetingSeriesUpdate,
    MeetingStatus,
    MeetingSummaryResponse,
    MeetingUpdate,
    MineFilter,
    MinutesActionResponse,
    MinutesReopen,
    MinutesSendBack,
    MinutesSendEmail,
    MinutesSubmit,
    OtherBusinessUpdate,
    ProceedingsUpdate,
)

router = APIRouter(tags=["meetings"])

CAN_READ = Depends(require_any_permission(permissions.MEETING_READ, permissions.MEETING_MANAGE))
CAN_WRITE = Depends(require_permission(permissions.MEETING_WRITE))
CAN_EDIT = Depends(require_any_permission(permissions.MEETING_WRITE, permissions.MEETING_MANAGE))
CAN_TAKE_MINUTES = Depends(require_any_permission(permissions.MEETING_READ, permissions.MEETING_MANAGE))
CAN_APPROVE_OR_MANAGE = Depends(
    require_any_permission(permissions.MEETING_READ, permissions.MEETING_WRITE, permissions.MEETING_MANAGE)
)

Limit = Query(25, ge=1, le=100)


@router.get(
    "/meeting-people",
    response_model=ListResponse[MeetingPersonResponse],
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def list_meeting_people(actor: CurrentActor, identity: Identity) -> ListResponse[MeetingPersonResponse]:
    """Active people in the organization (ids and names only) for meeting pickers."""
    return ListResponse(data=await service.list_meeting_people(identity, actor.organization_id))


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
    payload: MeetingCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
) -> MeetingDetailResponse:
    meeting = await service.create_meeting(session, actor, payload, names, communication)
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
    communication: Communication,
) -> MeetingDetailResponse:
    meeting = await service.update_meeting(session, actor, meeting_id, payload, names, communication)
    await session.commit()
    return meeting


@router.post("/meetings/{meeting_id}/cancel", response_model=MeetingDetailResponse, dependencies=[CAN_EDIT])
async def cancel_meeting(
    meeting_id: uuid.UUID,
    payload: MeetingCancel,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
) -> MeetingDetailResponse:
    meeting = await service.cancel_meeting(session, actor, meeting_id, payload, names, communication)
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


# --- Group B: Attendance, proceedings, decisions, action items ----------------


@router.put("/meetings/{meeting_id}/attendance", response_model=MeetingDetailResponse, dependencies=[CAN_TAKE_MINUTES])
async def set_attendance(
    meeting_id: uuid.UUID,
    payload: list[AttendanceItem],
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.set_attendance(session, actor, meeting_id, payload, names)
    await session.commit()
    return meeting


@router.patch(
    "/meetings/{meeting_id}/agenda/{item_id}/proceedings",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def update_agenda_proceedings(
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: ProceedingsUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.update_agenda_proceedings(session, actor, meeting_id, item_id, payload, names)
    await session.commit()
    return meeting


@router.patch("/meetings/{meeting_id}/other-business", response_model=MeetingDetailResponse, dependencies=[CAN_TAKE_MINUTES])
async def update_other_business(
    meeting_id: uuid.UUID,
    payload: OtherBusinessUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.update_other_business(session, actor, meeting_id, payload, names)
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/decisions",
    response_model=MeetingDecisionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_TAKE_MINUTES],
)
async def create_decision(
    meeting_id: uuid.UUID,
    payload: DecisionCreate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> MeetingDecisionResponse:
    decision = await service.create_decision(session, actor, meeting_id, payload)
    await session.commit()
    return decision


@router.patch(
    "/meetings/{meeting_id}/decisions/{decision_id}",
    response_model=MeetingDecisionResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def update_decision(
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
    payload: DecisionUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> MeetingDecisionResponse:
    decision = await service.update_decision(session, actor, meeting_id, decision_id, payload)
    await session.commit()
    return decision


@router.delete(
    "/meetings/{meeting_id}/decisions/{decision_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_TAKE_MINUTES],
)
async def delete_decision(
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> Response:
    await service.delete_decision(session, actor, meeting_id, decision_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/meetings/{meeting_id}/action-items",
    response_model=MeetingActionItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_TAKE_MINUTES],
)
async def create_action_item(
    meeting_id: uuid.UUID,
    payload: ActionItemCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingActionItemResponse:
    item = await service.create_action_item(session, actor, meeting_id, payload, names)
    await session.commit()
    return item


@router.patch(
    "/meetings/{meeting_id}/action-items/{item_id}",
    response_model=MeetingActionItemResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def update_action_item(
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: ActionItemUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    delivery: Delivery,
) -> MeetingActionItemResponse:
    item = await service.update_action_item(session, actor, meeting_id, item_id, payload, names, delivery)
    await session.commit()
    return item


@router.delete(
    "/meetings/{meeting_id}/action-items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_TAKE_MINUTES],
)
async def delete_action_item(
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Delivery,
) -> Response:
    await service.delete_action_item(session, actor, meeting_id, item_id, delivery)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/meeting-action-items/{item_id}",
    response_model=MeetingActionItemResponse,
    dependencies=[CAN_READ],
)
async def update_own_action_item(
    item_id: uuid.UUID,
    payload: ActionItemOwnerUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingActionItemResponse:
    item = await service.update_own_action_item(session, actor, item_id, payload, names)
    await session.commit()
    return item


@router.get(
    "/meeting-action-items",
    response_model=PageResponse[MeetingActionItemSummaryResponse],
    dependencies=[CAN_READ],
)
async def list_action_items(
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    mine: bool = Query(False),
    status_: Optional[ActionStatus] = Query(None, alias="status"),
    meeting_id: Optional[uuid.UUID] = Query(None),
    limit: int = Limit,
    cursor: Optional[str] = Query(None),
) -> PageResponse[MeetingActionItemSummaryResponse]:
    return await service.list_action_items(
        session,
        actor,
        names,
        mine=mine,
        status=status_,
        meeting_id=meeting_id,
        limit=limit,
        cursor=cursor,
    )


@router.get("/meetings/{meeting_id}/minutes/preview.pdf", dependencies=[CAN_READ])
async def preview_minutes_pdf(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> Response:
    pdf_bytes, filename = await service.preview_minutes_pdf(session, actor, meeting_id, names)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.post(
    "/meetings/{meeting_id}/minutes/submit",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def submit_minutes(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
    payload: Optional[MinutesSubmit] = Body(None),
) -> MeetingDetailResponse:
    meeting = await service.submit_minutes(
        session,
        actor,
        meeting_id,
        names,
        allow_empty=bool(payload and payload.allow_empty),
        communication_client=communication,
    )
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/minutes/approve",
    response_model=MinutesActionResponse,
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def approve_minutes(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    documents: Documents,
    communication: Communication,
    delivery: Delivery,
    revenue_activities: RevenueActivities,
) -> MinutesActionResponse:
    meeting = await service.approve_minutes(
        session,
        actor,
        meeting_id,
        names,
        documents,
        communication_client=communication,
        delivery_client=delivery,
        revenue_client=revenue_activities,
    )
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/minutes/send-back",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def send_back_minutes(
    meeting_id: uuid.UUID,
    payload: MinutesSendBack,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
) -> MeetingDetailResponse:
    meeting = await service.send_back_minutes(
        session, actor, meeting_id, payload, names, communication_client=communication
    )
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/minutes/reopen",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def reopen_minutes(
    meeting_id: uuid.UUID,
    payload: MinutesReopen,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingDetailResponse:
    meeting = await service.reopen_minutes(session, actor, meeting_id, payload, names)
    await session.commit()
    return meeting


@router.get("/meetings/{meeting_id}/minutes/{version}/pdf", dependencies=[CAN_READ])
async def get_version_minutes_pdf(
    meeting_id: uuid.UUID,
    version: int,
    session: DatabaseSession,
    actor: CurrentActor,
) -> Response:
    pdf_bytes, filename = await service.get_version_minutes_pdf(session, actor, meeting_id, version)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.post(
    "/meetings/{meeting_id}/minutes/{version}/store-pdf",
    response_model=MinutesActionResponse,
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def store_version_pdf(
    meeting_id: uuid.UUID,
    version: int,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    documents: Documents,
) -> MinutesActionResponse:
    meeting = await service.store_version_pdf(session, actor, meeting_id, version, names, documents)
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/minutes/{version}/send",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_APPROVE_OR_MANAGE],
)
async def send_minutes_email(
    meeting_id: uuid.UUID,
    version: int,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
    payload: Optional[MinutesSendEmail] = Body(None),
) -> MeetingDetailResponse:
    meeting = await service.send_minutes_email(
        session,
        actor,
        meeting_id,
        version,
        payload.extra_emails if payload else [],
        names,
        communication,
    )
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/action-items/sync-tasks",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def sync_action_items_tasks(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    delivery: Delivery,
) -> MeetingDetailResponse:
    meeting = await service.sync_action_items_tasks(session, actor, meeting_id, names, delivery)
    await session.commit()
    return meeting


@router.post(
    "/meetings/{meeting_id}/history/sync",
    response_model=MeetingDetailResponse,
    dependencies=[CAN_TAKE_MINUTES],
)
async def sync_meeting_history(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    revenue_activities: RevenueActivities,
) -> MeetingDetailResponse:
    meeting = await service.sync_meeting_history(session, actor, meeting_id, names, revenue_activities)
    await session.commit()
    return meeting


@router.get("/meetings/{meeting_id}/matters-arising", response_model=PageResponse[MeetingActionItemSummaryResponse], dependencies=[CAN_READ])
async def list_matters_arising(
    meeting_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    limit: int = Limit,
    cursor: Optional[str] = Query(None),
) -> PageResponse[MeetingActionItemSummaryResponse]:
    return await service.list_matters_arising(session, actor, meeting_id, names, limit=limit, cursor=cursor)


@router.get("/meeting-series", response_model=PageResponse[MeetingSeriesResponse], dependencies=[CAN_READ])
async def list_series(
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    is_active: Optional[bool] = Query(None),
    limit: int = Limit,
    cursor: Optional[str] = Query(None),
) -> PageResponse[MeetingSeriesResponse]:
    return await service.list_series(session, actor, names, is_active=is_active, limit=limit, cursor=cursor)


@router.post(
    "/meeting-series",
    response_model=MeetingSeriesCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_series(
    payload: MeetingSeriesCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
) -> MeetingSeriesCreateResponse:
    series = await service.create_series(session, actor, payload, names, communication_client=communication)
    await session.commit()
    return series


@router.patch(
    "/meeting-series/{series_id}",
    response_model=MeetingSeriesResponse,
    dependencies=[CAN_EDIT],
)
async def update_series(
    series_id: uuid.UUID,
    payload: MeetingSeriesUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
) -> MeetingSeriesResponse:
    series = await service.update_series(session, actor, series_id, payload, names)
    await session.commit()
    return series


@router.post(
    "/meeting-series/{series_id}/next",
    response_model=MeetingDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_next_series_meeting(
    series_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    names: Names,
    communication: Communication,
    payload: Optional[MeetingSeriesNextInput] = Body(None),
) -> MeetingDetailResponse:
    meeting = await service.create_next_series_meeting(
        session, actor, series_id, payload, names, communication_client=communication
    )
    await session.commit()
    return meeting
