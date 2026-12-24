"""Author/manager and reader routes for company announcements."""

import uuid
from typing import Optional

from fastapi import APIRouter, Body, Depends, Query, Response, status

import permissions
import services.announcements as service
from dependencies import (
    CurrentActorWithUnits,
    DatabaseSession,
    DocumentsClientDep,
    Identity,
    PeopleClientDep,
    SessionFactoryDep,
    require_any_permission_with_units,
    require_permission_with_units,
)
from schemas.announcements import (
    AnnouncementCreate,
    AnnouncementFileLinkOut,
    AnnouncementFileOut,
    AnnouncementFileUpload,
    AnnouncementLabel,
    AnnouncementOut,
    AnnouncementPublishRequest,
    AnnouncementReadersPage,
    AnnouncementStatus,
    AnnouncementUpdate,
    AudienceInput,
    AudiencePreviewResponse,
    ReaderAnnouncementOut,
    ReaderFilter,
    ReaderState,
    RemindResponse,
)
from schemas.common import PageResponse

router = APIRouter(tags=["announcements"])

CAN_POST = Depends(require_permission_with_units(permissions.ANNOUNCEMENT_POST))
CAN_POST_OR_MANAGE = Depends(
    require_any_permission_with_units(permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE)
)


# ── Author / manager endpoints ─────────────────────────────────────────────────────


@router.get("/announcements", response_model=PageResponse[AnnouncementOut], dependencies=[CAN_POST_OR_MANAGE])
async def list_announcements(
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    status_filter: Optional[AnnouncementStatus] = Query(None, alias="status"),
    label: Optional[AnnouncementLabel] = Query(None),
    q: Optional[str] = Query(None, max_length=200),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AnnouncementOut]:
    return await service.list_announcements(
        session, actor, status_filter=status_filter, label_filter=label, q=q, limit=limit, cursor=cursor
    )


@router.post(
    "/announcements",
    response_model=AnnouncementOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_POST],
)
async def create_announcement(
    payload: AnnouncementCreate,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    identity: Identity,
) -> AnnouncementOut:
    return await service.create_announcement(session, actor, identity, payload)


@router.post("/announcements/audience-preview", response_model=AudiencePreviewResponse, dependencies=[CAN_POST])
async def preview_audience(
    payload: AudienceInput,
    actor: CurrentActorWithUnits,
    identity: Identity,
    people: PeopleClientDep,
) -> AudiencePreviewResponse:
    return await service.preview_audience(actor, identity, people, payload)


@router.get("/announcements/{announcement_id}", response_model=AnnouncementOut, dependencies=[CAN_POST_OR_MANAGE])
async def get_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> AnnouncementOut:
    return await service.get_announcement(session, actor, announcement_id)


@router.patch("/announcements/{announcement_id}", response_model=AnnouncementOut, dependencies=[CAN_POST_OR_MANAGE])
async def update_announcement(
    announcement_id: uuid.UUID,
    payload: AnnouncementUpdate,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    identity: Identity,
) -> AnnouncementOut:
    return await service.update_announcement(session, actor, identity, announcement_id, payload)


@router.post("/announcements/{announcement_id}/publish", response_model=AnnouncementOut, dependencies=[CAN_POST_OR_MANAGE])
async def publish_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    session_factory: SessionFactoryDep,
    actor: CurrentActorWithUnits,
    identity: Identity,
    people: PeopleClientDep,
    payload: Optional[AnnouncementPublishRequest] = Body(default=None),
) -> AnnouncementOut:
    publish_at = payload.publish_at if payload is not None else None
    return await service.publish_announcement(
        session, session_factory, actor, identity, people, announcement_id, publish_at=publish_at
    )


@router.post("/announcements/{announcement_id}/end", response_model=AnnouncementOut, dependencies=[CAN_POST_OR_MANAGE])
async def end_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> AnnouncementOut:
    return await service.end_announcement(session, actor, announcement_id)


@router.post("/announcements/{announcement_id}/withdraw", response_model=AnnouncementOut, dependencies=[CAN_POST_OR_MANAGE])
async def withdraw_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> AnnouncementOut:
    return await service.withdraw_announcement(session, actor, announcement_id)


@router.post("/announcements/{announcement_id}/remind", response_model=RemindResponse, dependencies=[CAN_POST_OR_MANAGE])
async def remind_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> RemindResponse:
    return await service.remind_announcement(session, actor, announcement_id)


@router.get("/announcements/{announcement_id}/readers", response_model=AnnouncementReadersPage, dependencies=[CAN_POST_OR_MANAGE])
async def list_readers(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    identity: Identity,
    filter_by: Optional[ReaderFilter] = Query(None, alias="filter"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> AnnouncementReadersPage:
    return await service.list_readers(
        session, actor, identity, announcement_id, filter_by=filter_by, limit=limit, cursor=cursor
    )


@router.post(
    "/announcements/{announcement_id}/files",
    response_model=AnnouncementFileOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_POST_OR_MANAGE],
)
async def upload_announcement_file(
    announcement_id: uuid.UUID,
    payload: AnnouncementFileUpload,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    documents: DocumentsClientDep,
) -> AnnouncementFileOut:
    return await service.upload_file(session, actor, documents, announcement_id, payload)


@router.get(
    "/announcements/{announcement_id}/files/{file_id}",
    response_model=AnnouncementFileLinkOut,
    dependencies=[CAN_POST_OR_MANAGE],
)
async def get_announcement_file(
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    documents: DocumentsClientDep,
) -> AnnouncementFileLinkOut:
    return await service.get_author_file_link(session, actor, documents, announcement_id, file_id)


@router.delete(
    "/announcements/{announcement_id}/files/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_POST_OR_MANAGE],
)
async def delete_announcement_file(
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> Response:
    await service.delete_file(session, actor, announcement_id, file_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Reader endpoints (self-service, no permission code required) ───────────────────


@router.get("/me/announcements", response_model=PageResponse[ReaderAnnouncementOut])
async def list_my_announcements(
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    state: ReaderState = Query("current"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ReaderAnnouncementOut]:
    return await service.list_my_announcements(session, actor, state=state, limit=limit, cursor=cursor)


@router.get("/me/announcements/{announcement_id}", response_model=ReaderAnnouncementOut)
async def get_my_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> ReaderAnnouncementOut:
    return await service.get_my_announcement(session, actor, announcement_id)


@router.post("/me/announcements/{announcement_id}/read", response_model=ReaderAnnouncementOut)
async def read_my_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> ReaderAnnouncementOut:
    return await service.mark_read(session, actor, announcement_id)


@router.post("/me/announcements/{announcement_id}/confirm", response_model=ReaderAnnouncementOut)
async def confirm_my_announcement(
    announcement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
) -> ReaderAnnouncementOut:
    return await service.confirm_read(session, actor, announcement_id)


@router.get("/me/announcements/{announcement_id}/files/{file_id}", response_model=AnnouncementFileLinkOut)
async def get_my_announcement_file(
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActorWithUnits,
    documents: DocumentsClientDep,
) -> AnnouncementFileLinkOut:
    return await service.get_reader_file_link(session, actor, documents, announcement_id, file_id)
