"""
Business logic for company announcements.

Key invariants:
- Everything is scoped by `organization_id`. Outside the caller's reach is 404.
- Permission reach is checked on create, edit, schedule, AND again at publish.
- Audience resolution over Identity/People happens BEFORE opening the write transaction.
- Publishing uses a guarded UPDATE (`status IN ('draft', 'scheduled')`) so double publish or a
  withdrawn scheduled notice never notifies twice or goes out.
- Late joiners (`joined_later=True`) may read/confirm while published, but are never counted in
  totals, reminded, or listed as unread/unconfirmed.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from pydantic import ValidationError
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import permissions
import services.announcement_files as announcement_files
import services.announcement_worker as announcement_worker
import services.local_time as local_time
import services.notification_service as notification_service
import services.pagination as pagination
import services.subject_cleanup as subject_cleanup
from exceptions import (
    AnnouncementFileInvalidError,
    AnnouncementFileNotFoundError,
    AnnouncementNotFoundError,
    AnnouncementStateError,
    CommunicationServiceError,
    PermissionDeniedError,
    ValidationFailedError,
)
from models.announcement import Announcement, AnnouncementFile, AnnouncementRecipient
from schemas.announcements import (
    AnnouncementCreate,
    AnnouncementFileLinkOut,
    AnnouncementFileOut,
    AnnouncementFileUpload,
    AnnouncementOut,
    AnnouncementReaderOut,
    AnnouncementReadersPage,
    AnnouncementTotals,
    AnnouncementUpdate,
    AudienceInput,
    AudiencePreviewResponse,
    ReaderAnnouncementOut,
    ReaderFilter,
    ReaderState,
    RemindResponse,
)
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.notifications import NotificationCreate, SubjectInput
from services.audit_client import audit_client
from services.documents_client import DocumentsClient
from services.identity_client import Actor, IdentityClient
from services.people_client import PeopleClient

logger = logging.getLogger("communication.announcements")
_STAFF_READER_TYPES = frozenset({"employee", "contractor", "client_admin"})
_background_tasks: set[asyncio.Task] = set()


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    return local_time.as_utc(value)


def _uuid_list(raw: list | None) -> list[uuid.UUID]:
    return [uuid.UUID(str(item)) for item in (raw or ())]


def _can_manage(actor: Actor) -> bool:
    return actor.is_company_wide(permissions.ANNOUNCEMENT_MANAGE)


def _has_post(actor: Actor) -> bool:
    return actor.has(permissions.ANNOUNCEMENT_POST) and not actor.only_own(permissions.ANNOUNCEMENT_POST)


def _is_author_or_manager(actor: Actor, announcement: Announcement) -> bool:
    return _can_manage(actor) or announcement.author_user_id == actor.user_id


async def _ensure_audience_reach(
    actor: Actor,
    identity: IdentityClient,
    audience_kind: str,
    unit_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    """Enforce that `actor` may post to the chosen audience; 403 otherwise."""
    if not _has_post(actor):
        raise PermissionDeniedError(permissions.ANNOUNCEMENT_POST)
    if actor.is_company_wide(permissions.ANNOUNCEMENT_POST):
        return

    allowed_units = actor.allowed_units(permissions.ANNOUNCEMENT_POST)
    if not allowed_units:
        raise PermissionDeniedError(permissions.ANNOUNCEMENT_POST)

    if audience_kind == "everyone":
        raise PermissionDeniedError(
            permissions.ANNOUNCEMENT_POST,
            "Company-wide posting requires organization-wide announcement access.",
        )
    if audience_kind == "units":
        outside = [uid for uid in unit_ids if uid not in allowed_units]
        if outside:
            raise PermissionDeniedError(
                permissions.ANNOUNCEMENT_POST,
                "You may only post to units inside your access scope.",
            )
        return

    # audience_kind == "people": verify every chosen person belongs to the poster's units.
    staff_in_scope, _ = await identity.staff_people(actor.organization_id, list(allowed_units))
    allowed_user_ids = {person.id for person in staff_in_scope}
    if any(uid not in allowed_user_ids for uid in user_ids):
        raise PermissionDeniedError(
            permissions.ANNOUNCEMENT_POST,
            "You may only select people inside your access scope.",
        )


def _ensure_can_mutate(actor: Actor, announcement: Announcement) -> None:
    """
    Managers can mutate any announcement in their org.
    Authors who lost `post` (or hold it own-records-only) cannot mutate even their own notice.
    Non-authors without `manage` get 404.
    """
    if _can_manage(actor):
        return
    if announcement.author_user_id != actor.user_id:
        raise AnnouncementNotFoundError(str(announcement.id))
    if not _has_post(actor):
        raise PermissionDeniedError(
            permissions.ANNOUNCEMENT_POST,
            "You no longer have permission to change announcements.",
        )


async def _load_for_author_or_manager(
    session: AsyncSession, actor: Actor, announcement_id: uuid.UUID
) -> Announcement:
    announcement = await session.get(Announcement, announcement_id)
    if announcement is None or announcement.organization_id != actor.organization_id:
        raise AnnouncementNotFoundError(str(announcement_id))
    if not _is_author_or_manager(actor, announcement):
        raise AnnouncementNotFoundError(str(announcement_id))
    return announcement


async def _load_files(session: AsyncSession, announcement_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[AnnouncementFileOut]]:
    if not announcement_ids:
        return {}
    rows = (
        await session.execute(
            select(AnnouncementFile)
            .where(
                AnnouncementFile.announcement_id.in_(announcement_ids),
                AnnouncementFile.removed_at.is_(None),
            )
            .order_by(AnnouncementFile.uploaded_at.asc(), AnnouncementFile.id.asc())
        )
    ).scalars().all()
    by_ann: dict[uuid.UUID, list[AnnouncementFileOut]] = {}
    for row in rows:
        by_ann.setdefault(row.announcement_id, []).append(
            AnnouncementFileOut(
                id=row.id,
                name=row.name,
                mime_type=row.mime_type,
                size_bytes=row.size_bytes,
                uploaded_at=_utc(row.uploaded_at),
            )
        )
    return by_ann


async def _totals_for(session: AsyncSession, announcement: Announcement) -> AnnouncementTotals:
    row = (
        await session.execute(
            select(
                func.count(AnnouncementRecipient.id),
                func.sum(case((AnnouncementRecipient.first_read_at.is_not(None), 1), else_=0)),
                func.sum(
                    case(
                        (
                            (AnnouncementRecipient.confirmed_at.is_not(None))
                            & (AnnouncementRecipient.confirmed_version == announcement.confirm_version),
                            1,
                        ),
                        else_=0,
                    )
                ),
            ).where(
                AnnouncementRecipient.announcement_id == announcement.id,
                AnnouncementRecipient.joined_later.is_(False),
            )
        )
    ).one()
    return AnnouncementTotals(recipients=int(row[0] or 0), read=int(row[1] or 0), confirmed=int(row[2] or 0))


async def _serialize(
    session: AsyncSession,
    announcement: Announcement,
    *,
    files: Optional[list[AnnouncementFileOut]] = None,
    include_totals: bool = True,
) -> AnnouncementOut:
    if files is None:
        files = (await _load_files(session, [announcement.id])).get(announcement.id, [])
    totals = await _totals_for(session, announcement) if include_totals and announcement.status in ("published", "ended") else None
    return AnnouncementOut(
        id=announcement.id,
        organization_id=announcement.organization_id,
        title=announcement.title,
        message=announcement.message,
        label=announcement.label,
        status=announcement.status,
        audience_kind=announcement.audience_kind,
        audience_unit_ids=_uuid_list(announcement.audience_unit_ids),
        audience_user_ids=_uuid_list(announcement.audience_user_ids),
        expanded_unit_ids=_uuid_list(announcement.expanded_unit_ids),
        without_login_count=announcement.without_login_count,
        publish_at=_utc(announcement.publish_at),
        published_at=_utc(announcement.published_at),
        ends_at=_utc(announcement.ends_at),
        ended_at=_utc(announcement.ended_at),
        version=announcement.version,
        confirm_version=announcement.confirm_version,
        edited_at=_utc(announcement.edited_at),
        author_user_id=announcement.author_user_id,
        author_name=announcement.author_name,
        files=files,
        totals=totals,
        created_at=_utc(announcement.created_at),
        updated_at=_utc(announcement.updated_at),
    )


def _validate_times(
    publish_at_utc: Optional[datetime],
    ends_at_utc: Optional[datetime],
    now: datetime,
    *,
    require_future_publish: bool = True,
) -> None:
    if require_future_publish and publish_at_utc is not None and publish_at_utc <= now:
        raise ValidationFailedError([{"field": "publish_at", "message": "Scheduled time must be in the future."}])
    if ends_at_utc is not None:
        reference = publish_at_utc if publish_at_utc is not None and publish_at_utc > now else now
        if ends_at_utc <= reference:
            raise ValidationFailedError([{"field": "ends_at", "message": "End time must be after publish time."}])


def _on_background_send_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Background announcement send failed: %s", exc)


def _schedule_background_send(
    session_factory: async_sessionmaker[AsyncSession],
    announcement_id: uuid.UUID,
) -> None:
    task = asyncio.get_running_loop().create_task(
        announcement_worker.send_unsent_for_announcement(session_factory, announcement_id)
    )
    _background_tasks.add(task)
    task.add_done_callback(_on_background_send_done)


def _audit(actor: Actor, announcement: Announcement, action: str, event_type: str, changes=()) -> None:
    audit_client.record(
        actor.organization_id,
        category="announcements",
        event_type=event_type,
        action=action,
        subject_type="communication.announcement",
        subject_id=announcement.id,
        subject_label=announcement.title,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=changes,
    )


# ── Author / manager operations ────────────────────────────────────────────────────


async def preview_audience(
    actor: Actor,
    identity: IdentityClient,
    people: PeopleClient,
    payload: AudienceInput,
) -> AudiencePreviewResponse:
    unit_ids = list(dict.fromkeys(payload.audience_unit_ids)) if payload.audience_kind == "units" else []
    user_ids = list(dict.fromkeys(payload.audience_user_ids)) if payload.audience_kind == "people" else []
    await _ensure_audience_reach(actor, identity, payload.audience_kind, unit_ids, user_ids)

    recipients, _, without_login = await announcement_worker.resolve_audience(
        identity,
        people,
        actor.organization_id,
        payload.audience_kind,
        [str(uid) for uid in unit_ids],
        [str(uid) for uid in user_ids],
    )
    return AudiencePreviewResponse(recipient_count=len(recipients), without_login_count=without_login)


async def list_announcements(
    session: AsyncSession,
    actor: Actor,
    *,
    status_filter: Optional[str] = None,
    label_filter: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[AnnouncementOut]:
    query = select(Announcement).where(Announcement.organization_id == actor.organization_id)
    if not _can_manage(actor):
        query = query.where(Announcement.author_user_id == actor.user_id)
    if status_filter:
        query = query.where(Announcement.status == status_filter)
    if label_filter:
        query = query.where(Announcement.label == label_filter)
    if q and q.strip():
        term = f"%{q.strip()}%"
        query = query.where(or_(Announcement.title.ilike(term), Announcement.message.ilike(term)))

    rows, page = await pagination.paginate_by_id(session, query, Announcement, limit, cursor)
    files_map = await _load_files(session, [row.id for row in rows])
    items = [await _serialize(session, row, files=files_map.get(row.id, [])) for row in rows]
    return PageResponse(data=items, page=page)


async def get_announcement(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> AnnouncementOut:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    return await _serialize(session, announcement)


async def create_announcement(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    payload: AnnouncementCreate,
) -> AnnouncementOut:
    unit_ids = list(dict.fromkeys(payload.audience_unit_ids)) if payload.audience_kind == "units" else []
    user_ids = list(dict.fromkeys(payload.audience_user_ids)) if payload.audience_kind == "people" else []
    await _ensure_audience_reach(actor, identity, payload.audience_kind, unit_ids, user_ids)

    now = datetime.now(timezone.utc)
    zone = await local_time.organization_zone(identity, actor.organization_id) if (payload.publish_at or payload.ends_at) else None
    publish_at_utc = local_time.to_utc(payload.publish_at, zone) if payload.publish_at and zone else None
    ends_at_utc = local_time.to_utc(payload.ends_at, zone) if payload.ends_at and zone else None
    _validate_times(publish_at_utc, ends_at_utc, now)

    status = "scheduled" if publish_at_utc is not None else "draft"
    announcement = Announcement(
        organization_id=actor.organization_id,
        title=payload.title,
        message=payload.message,
        label=payload.label,
        status=status,
        audience_kind=payload.audience_kind,
        audience_unit_ids=[str(uid) for uid in unit_ids],
        audience_user_ids=[str(uid) for uid in user_ids],
        expanded_unit_ids=[],
        publish_at=publish_at_utc,
        ends_at=ends_at_utc,
        version=1,
        confirm_version=1,
        author_user_id=actor.user_id,
        author_name=actor.name,
        created_at=now,
        updated_at=now,
    )
    session.add(announcement)
    await session.commit()
    await session.refresh(announcement)
    return await _serialize(session, announcement, files=[])


async def update_announcement(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    announcement_id: uuid.UUID,
    payload: AnnouncementUpdate,
) -> AnnouncementOut:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    _ensure_can_mutate(actor, announcement)

    initial_status = announcement.status
    if initial_status in ("ended", "withdrawn"):
        raise AnnouncementStateError(f"Cannot edit an announcement that is {initial_status}.")

    initial_audience = announcement_worker.audience_key(
        announcement.audience_kind, announcement.audience_unit_ids, announcement.audience_user_ids
    )
    fields_set = payload.model_fields_set

    if initial_status == "published":
        if any(f in fields_set for f in ("audience_kind", "audience_unit_ids", "audience_user_ids")):
            raise ValidationFailedError([{"field": "audience_kind", "message": "Cannot change the audience after publishing."}])
        if "publish_at" in fields_set:
            raise ValidationFailedError([{"field": "publish_at", "message": "Cannot reschedule an already published announcement."}])
        # Release the read transaction before calling Identity over the network.
        await session.rollback()
        zone = await local_time.organization_zone(identity, actor.organization_id) if "ends_at" in fields_set else None
    else:
        # Draft or scheduled: compute target audience and re-check reach for non-managers on every PATCH.
        new_kind = payload.audience_kind or announcement.audience_kind
        new_units = (
            list(dict.fromkeys(payload.audience_unit_ids or ()))
            if "audience_unit_ids" in fields_set
            else _uuid_list(announcement.audience_unit_ids)
        )
        new_users = (
            list(dict.fromkeys(payload.audience_user_ids or ()))
            if "audience_user_ids" in fields_set
            else _uuid_list(announcement.audience_user_ids)
        )
        if new_kind == "units" and not new_units:
            raise ValidationFailedError([{"field": "audience_unit_ids", "message": "Choose at least one unit."}])
        if new_kind == "people" and not new_users:
            raise ValidationFailedError([{"field": "audience_user_ids", "message": "Choose at least one person."}])
        if new_kind != "units":
            new_units = []
        if new_kind != "people":
            new_users = []

        # Release the read transaction before calling Identity over the network.
        await session.rollback()
        if not _can_manage(actor):
            await _ensure_audience_reach(actor, identity, new_kind, new_units, new_users)
        zone = (
            await local_time.organization_zone(identity, actor.organization_id)
            if ("publish_at" in fields_set or "ends_at" in fields_set)
            else None
        )

    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        await session.rollback()
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    locked_status = locked.status
    if locked_status in ("ended", "withdrawn"):
        await session.rollback()
        raise AnnouncementStateError(f"Cannot edit an announcement that is {locked_status}.")
    if locked_status != initial_status:
        await session.rollback()
        raise AnnouncementStateError("Announcement state changed while saving. Reload and try again.")

    now = datetime.now(timezone.utc)
    if locked.status == "published":
        changes: list[tuple[str, object, object]] = []
        if payload.title is not None and payload.title != locked.title:
            changes.append(("title", locked.title, payload.title))
            locked.title = payload.title
        if payload.message is not None and payload.message != locked.message:
            changes.append(("message", locked.message, payload.message))
            locked.message = payload.message
        if payload.label is not None and payload.label != locked.label:
            changes.append(("label", locked.label, payload.label))
            locked.label = payload.label
        if "ends_at" in fields_set:
            new_ends = local_time.to_utc(payload.ends_at, zone) if payload.ends_at is not None and zone else None
            _validate_times(None, new_ends, now, require_future_publish=False)
            changes.append(("ends_at", _utc(locked.ends_at), new_ends))
            locked.ends_at = new_ends

        if changes or (locked.label == "must_read" and payload.confirm_again):
            locked.version += 1
            locked.edited_at = now
            if locked.label == "must_read" and payload.confirm_again:
                old_confirm_version = locked.confirm_version
                locked.confirm_version = locked.version
                locked.confirm_reset_at = now
                changes.append(("confirm_version", old_confirm_version, locked.confirm_version))
            locked.updated_at = now
            await session.commit()
            await session.refresh(locked)
            _audit(actor, locked, "update", "communication.announcement.updated", changes=changes)
        return await _serialize(session, locked)

    # Draft or scheduled: guard against a concurrent audience change invalidating our reach check.
    if announcement_worker.audience_key(locked.audience_kind, locked.audience_unit_ids, locked.audience_user_ids) != initial_audience:
        await session.rollback()
        raise AnnouncementStateError("Announcement audience changed while saving. Reload and try again.")

    new_publish = (
        local_time.to_utc(payload.publish_at, zone) if payload.publish_at is not None and zone else None
    ) if "publish_at" in fields_set else _utc(locked.publish_at)
    new_ends = (
        local_time.to_utc(payload.ends_at, zone) if payload.ends_at is not None and zone else None
    ) if "ends_at" in fields_set else _utc(locked.ends_at)
    _validate_times(new_publish, new_ends, now, require_future_publish=("publish_at" in fields_set and new_publish is not None))

    if payload.title is not None:
        locked.title = payload.title
    if payload.message is not None:
        locked.message = payload.message
    if payload.label is not None:
        locked.label = payload.label
    locked.audience_kind = new_kind
    locked.audience_unit_ids = [str(uid) for uid in new_units]
    locked.audience_user_ids = [str(uid) for uid in new_users]
    locked.publish_at = new_publish
    locked.ends_at = new_ends
    if "publish_at" in fields_set:
        locked.status = "scheduled" if new_publish is not None else "draft"
    locked.updated_at = now
    await session.commit()
    await session.refresh(locked)
    return await _serialize(session, locked)


async def publish_announcement(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    actor: Actor,
    identity: IdentityClient,
    people: PeopleClient,
    announcement_id: uuid.UUID,
    publish_at: Optional[datetime] = None,
) -> AnnouncementOut:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    _ensure_can_mutate(actor, announcement)

    if announcement.status == "published":
        return await _serialize(session, announcement)
    if announcement.status in ("ended", "withdrawn"):
        raise AnnouncementStateError(f"Cannot publish an announcement that is {announcement.status}.")

    unit_ids = _uuid_list(announcement.audience_unit_ids)
    user_ids = _uuid_list(announcement.audience_user_ids)
    kind = announcement.audience_kind
    ends_at_utc = _utc(announcement.ends_at)
    expected_audience = announcement_worker.audience_key(kind, announcement.audience_unit_ids, announcement.audience_user_ids)
    now = datetime.now(timezone.utc)

    # Release the read transaction before calling Identity / People over the network.
    await session.rollback()

    # Non-managers must still have reach over the audience at publish time.
    if not _can_manage(actor):
        await _ensure_audience_reach(actor, identity, kind, unit_ids, user_ids)

    if publish_at is not None:
        zone = await local_time.organization_zone(identity, actor.organization_id)
        publish_at_utc = local_time.to_utc(publish_at, zone)
        _validate_times(publish_at_utc, ends_at_utc, now)
        locked = await announcement_worker.lock_announcement(
            session, announcement_id, organization_id=actor.organization_id
        )
        if locked is None or not _is_author_or_manager(actor, locked):
            await session.rollback()
            raise AnnouncementNotFoundError(str(announcement_id))
        _ensure_can_mutate(actor, locked)
        if locked.status == "published":
            return await _serialize(session, locked)
        if locked.status not in ("draft", "scheduled"):
            await session.rollback()
            raise AnnouncementStateError("Announcement could not be scheduled from its current state.")
        if announcement_worker.audience_key(locked.audience_kind, locked.audience_unit_ids, locked.audience_user_ids) != expected_audience:
            await session.rollback()
            raise AnnouncementStateError("Announcement audience changed while scheduling. Reload and try again.")
        _validate_times(publish_at_utc, _utc(locked.ends_at), datetime.now(timezone.utc))
        locked.status = "scheduled"
        locked.publish_at = publish_at_utc
        locked.updated_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(locked)
        return await _serialize(session, locked)

    _validate_times(None, ends_at_utc, now, require_future_publish=False)

    recipient_ids, expanded_units, without_login = await announcement_worker.resolve_audience(
        identity,
        people,
        actor.organization_id,
        kind,
        [str(uid) for uid in unit_ids],
        [str(uid) for uid in user_ids],
    )

    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        await session.rollback()
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    if locked.status == "published":
        return await _serialize(session, locked)
    if locked.status not in ("draft", "scheduled"):
        await session.rollback()
        raise AnnouncementStateError("Announcement could not be published from its current state.")
    if announcement_worker.audience_key(locked.audience_kind, locked.audience_unit_ids, locked.audience_user_ids) != expected_audience:
        await session.rollback()
        raise AnnouncementStateError("Announcement audience changed while publishing. Reload and try again.")

    moment = datetime.now(timezone.utc)
    _validate_times(None, _utc(locked.ends_at), moment, require_future_publish=False)
    locked.status = "published"
    locked.published_at = moment
    locked.publish_at = None
    locked.expanded_unit_ids = [str(uid) for uid in expanded_units]
    locked.without_login_count = without_login
    locked.updated_at = moment
    for uid in recipient_ids:
        session.add(
            AnnouncementRecipient(
                announcement_id=announcement_id,
                user_id=uid,
                joined_later=False,
                notified_at=None,
                created_at=moment,
            )
        )
    await session.commit()
    await session.refresh(locked)
    _audit(actor, locked, "publish", "communication.announcement.published", changes=[("recipients", None, len(recipient_ids))])
    _schedule_background_send(session_factory, announcement_id)
    return await _serialize(session, locked)


async def end_announcement(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> AnnouncementOut:
    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    if locked.status == "ended":
        return await _serialize(session, locked)
    if locked.status != "published":
        raise AnnouncementStateError("Only a published announcement can be ended.")
    now = datetime.now(timezone.utc)
    locked.status = "ended"
    locked.ended_at = now
    locked.updated_at = now
    await session.commit()
    await session.refresh(locked)
    _audit(actor, locked, "end", "communication.announcement.ended")
    return await _serialize(session, locked)


async def withdraw_announcement(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> AnnouncementOut:
    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    if locked.status == "withdrawn":
        return await _serialize(session, locked)
    if locked.status == "ended":
        raise AnnouncementStateError("An ended announcement cannot be withdrawn.")
    now = datetime.now(timezone.utc)
    locked.status = "withdrawn"
    locked.updated_at = now
    # Remove inbox items, notifications, and deliveries in the same transaction as withdrawal.
    await subject_cleanup.delete_subject(
        session, actor.organization_id, announcement_worker.ANNOUNCEMENT_SUBJECT, announcement_id
    )
    await session.commit()
    await session.refresh(locked)
    _audit(actor, locked, "withdraw", "communication.announcement.withdrawn")
    return await _serialize(session, locked)


async def remind_announcement(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> RemindResponse:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    _ensure_can_mutate(actor, announcement)
    if announcement.status != "published":
        raise AnnouncementStateError("Reminders can only be sent for published announcements.")

    now = datetime.now(timezone.utc)
    cooldown = now - announcement_worker.MANUAL_REMINDER_COOLDOWN
    total_reminded = 0
    while True:
        locked = await announcement_worker.lock_announcement(
            session, announcement_id, organization_id=actor.organization_id
        )
        if locked is None or locked.status != "published":
            await session.rollback()
            if total_reminded == 0:
                raise AnnouncementStateError("Reminders can only be sent for published announcements.")
            break
        pending_cond = (
            or_(
                AnnouncementRecipient.confirmed_version.is_(None),
                AnnouncementRecipient.confirmed_version < locked.confirm_version,
            )
            if locked.label == "must_read"
            else AnnouncementRecipient.first_read_at.is_(None)
        )
        rows = list(
            (
                await session.execute(
                    select(AnnouncementRecipient)
                    .where(
                        AnnouncementRecipient.announcement_id == locked.id,
                        AnnouncementRecipient.joined_later.is_(False),
                        pending_cond,
                        or_(
                            AnnouncementRecipient.last_reminded_at.is_(None),
                            AnnouncementRecipient.last_reminded_at <= cooldown,
                        ),
                    )
                    .order_by(AnnouncementRecipient.id)
                    .limit(announcement_worker.SEND_BATCH_SIZE)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
        )
        if not rows:
            break
        payload = NotificationCreate(
            organization_id=locked.organization_id,
            recipient_user_ids=[row.user_id for row in rows],
            event_type=announcement_worker.REMINDER_EVENT,
            title=locked.title,
            body=f"Reminder: {locked.title}",
            action_url=f"/announcements/{locked.id}",
            subject=SubjectInput(type=announcement_worker.ANNOUNCEMENT_SUBJECT, id=locked.id),
            urgency="high",
            source_event_id=uuid.uuid4(),
            data={
                "announcement_title": locked.title,
                "announcement_label": locked.label,
                "link": f"/announcements/{locked.id}",
            },
        )
        await notification_service.create_notification(session, payload)
        await session.execute(
            update(AnnouncementRecipient)
            .where(AnnouncementRecipient.id.in_([row.id for row in rows]))
            .values(last_reminded_at=now)
        )
        await session.commit()
        total_reminded += len(rows)
    return RemindResponse(reminded=total_reminded)


async def list_readers(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    announcement_id: uuid.UUID,
    *,
    filter_by: Optional[ReaderFilter] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> AnnouncementReadersPage:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    totals = await _totals_for(session, announcement)

    query = select(AnnouncementRecipient).where(
        AnnouncementRecipient.announcement_id == announcement.id,
        AnnouncementRecipient.joined_later.is_(False),
    )
    if filter_by == "read":
        query = query.where(AnnouncementRecipient.first_read_at.is_not(None))
    elif filter_by == "unread":
        query = query.where(AnnouncementRecipient.first_read_at.is_(None))
    elif filter_by == "confirmed":
        query = query.where(
            AnnouncementRecipient.confirmed_at.is_not(None),
            AnnouncementRecipient.confirmed_version == announcement.confirm_version,
        )
    elif filter_by == "unconfirmed":
        query = query.where(
            or_(
                AnnouncementRecipient.confirmed_at.is_(None),
                AnnouncementRecipient.confirmed_version < announcement.confirm_version,
            )
        )

    rows, page = await pagination.paginate_by_id(session, query, AnnouncementRecipient, limit, cursor)
    names = await identity.people_names(actor.organization_id, [row.user_id for row in rows]) if rows else {}
    data = [
        AnnouncementReaderOut(
            id=row.id,
            user_id=row.user_id,
            name=names.get(row.user_id),
            joined_later=row.joined_later,
            notified_at=_utc(row.notified_at),
            first_read_at=_utc(row.first_read_at),
            confirmed_at=_utc(row.confirmed_at),
            confirmed_version=row.confirmed_version,
            is_confirmed=(row.confirmed_at is not None and row.confirmed_version == announcement.confirm_version),
            last_reminded_at=_utc(row.last_reminded_at),
        )
        for row in rows
    ]
    return AnnouncementReadersPage(
        data=data, totals=totals, next_cursor=page.next_cursor, has_more=page.has_more, limit=page.limit
    )


async def upload_file(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    announcement_id: uuid.UUID,
    payload: AnnouncementFileUpload,
) -> AnnouncementFileOut:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    _ensure_can_mutate(actor, announcement)
    if announcement.status not in ("draft", "scheduled", "published"):
        raise AnnouncementStateError(f"Cannot add files to an announcement that is {announcement.status}.")

    active_count = await session.scalar(
        select(func.count(AnnouncementFile.id)).where(
            AnnouncementFile.announcement_id == announcement.id,
            AnnouncementFile.removed_at.is_(None),
        )
    )
    if (active_count or 0) >= announcement_files.MAX_FILES_PER_ANNOUNCEMENT:
        raise AnnouncementFileInvalidError("An announcement may have at most 10 files.")

    file_name = announcement_files.clean_file_name(payload.file_name)
    content, mime_type, sha256 = announcement_files.decode_and_validate(payload.content_base64)
    # Release the read transaction before storing the file over the network.
    await session.rollback()
    stored = await documents.store_file(
        organization_id=actor.organization_id,
        owner_user_id=actor.user_id,
        announcement_id=announcement_id,
        file_name=file_name,
        mime_type=mime_type,
        content=content,
    )

    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        await session.rollback()
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    locked_status = locked.status
    if locked_status not in ("draft", "scheduled", "published"):
        await session.rollback()
        raise AnnouncementStateError(f"Cannot add files to an announcement that is {locked_status}.")

    active_count = await session.scalar(
        select(func.count(AnnouncementFile.id)).where(
            AnnouncementFile.announcement_id == locked.id,
            AnnouncementFile.removed_at.is_(None),
        )
    )
    if (active_count or 0) >= announcement_files.MAX_FILES_PER_ANNOUNCEMENT:
        await session.rollback()
        raise AnnouncementStateError("An announcement may have at most 10 files.")

    now = datetime.now(timezone.utc)
    record = AnnouncementFile(
        announcement_id=locked.id,
        document_id=stored.document_id,
        name=file_name,
        mime_type=mime_type,
        size_bytes=len(content),
        sha256=sha256,
        uploaded_by=actor.user_id,
        uploaded_at=now,
    )
    session.add(record)
    if locked.status == "published":
        locked.version += 1
        locked.edited_at = now
        locked.updated_at = now
    await session.commit()
    await session.refresh(record)
    return AnnouncementFileOut(
        id=record.id,
        name=record.name,
        mime_type=record.mime_type,
        size_bytes=record.size_bytes,
        uploaded_at=_utc(record.uploaded_at),
    )


async def delete_file(
    session: AsyncSession,
    actor: Actor,
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
) -> None:
    locked = await announcement_worker.lock_announcement(
        session, announcement_id, organization_id=actor.organization_id
    )
    if locked is None or not _is_author_or_manager(actor, locked):
        await session.rollback()
        raise AnnouncementNotFoundError(str(announcement_id))
    _ensure_can_mutate(actor, locked)
    locked_status = locked.status
    if locked_status not in ("draft", "scheduled", "published"):
        await session.rollback()
        raise AnnouncementStateError(f"Cannot remove files from an announcement that is {locked_status}.")

    record = (
        await session.execute(
            select(AnnouncementFile)
            .where(AnnouncementFile.id == file_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if record is None or record.announcement_id != locked.id or record.removed_at is not None:
        await session.rollback()
        raise AnnouncementFileNotFoundError(str(file_id))

    now = datetime.now(timezone.utc)
    record.removed_at = now
    if locked.status == "published":
        locked.version += 1
        locked.edited_at = now
        locked.updated_at = now
    await session.commit()


async def get_author_file_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
) -> AnnouncementFileLinkOut:
    announcement = await _load_for_author_or_manager(session, actor, announcement_id)
    record = await session.get(AnnouncementFile, file_id)
    if record is None or record.announcement_id != announcement.id or record.removed_at is not None:
        raise AnnouncementFileNotFoundError(str(file_id))
    link = await documents.file_link(
        organization_id=actor.organization_id,
        announcement_id=announcement.id,
        document_id=record.document_id,
        for_user_id=actor.user_id,
    )
    if link is None:
        raise AnnouncementFileNotFoundError(str(file_id))
    return AnnouncementFileLinkOut(url=link.url, expires_at=link.expires_at, file_name=record.name)


# ── Reader operations (/me/announcements) ──────────────────────────────────────────


def _reader_is_eligible(actor: Actor, announcement: Announcement, recipient: Optional[AnnouncementRecipient]) -> bool:
    if announcement.organization_id != actor.organization_id:
        return False
    if announcement.status not in ("published", "ended"):
        return False
    if recipient is not None:
        return True
    if announcement.status != "published":
        return False
    if actor.user_type not in _STAFF_READER_TYPES:
        return False
    if announcement.audience_kind == "everyone":
        return True
    if announcement.audience_kind == "units" and actor.member_unit_ids:
        expanded = {uuid.UUID(uid) for uid in (announcement.expanded_unit_ids or ())}
        return bool(actor.member_unit_ids & expanded)
    return False


async def _load_for_reader(
    session: AsyncSession, actor: Actor, announcement_id: uuid.UUID
) -> tuple[Announcement, Optional[AnnouncementRecipient]]:
    announcement = await session.get(Announcement, announcement_id)
    if announcement is None or announcement.organization_id != actor.organization_id:
        raise AnnouncementNotFoundError(str(announcement_id))
    recipient = (
        await session.execute(
            select(AnnouncementRecipient).where(
                AnnouncementRecipient.announcement_id == announcement.id,
                AnnouncementRecipient.user_id == actor.user_id,
            )
        )
    ).scalars().first()
    if not _reader_is_eligible(actor, announcement, recipient):
        raise AnnouncementNotFoundError(str(announcement_id))
    return announcement, recipient


def _serialize_reader(
    announcement: Announcement,
    recipient: Optional[AnnouncementRecipient],
    files: list[AnnouncementFileOut],
) -> ReaderAnnouncementOut:
    confirmed_ver = recipient.confirmed_version if recipient else None
    is_confirmed = (
        recipient is not None
        and recipient.confirmed_at is not None
        and confirmed_ver == announcement.confirm_version
    )
    return ReaderAnnouncementOut(
        id=announcement.id,
        title=announcement.title,
        message=announcement.message,
        label=announcement.label,
        status=announcement.status,
        published_at=_utc(announcement.published_at),
        ends_at=_utc(announcement.ends_at),
        ended_at=_utc(announcement.ended_at),
        version=announcement.version,
        confirm_version=announcement.confirm_version,
        edited_at=_utc(announcement.edited_at),
        author_name=announcement.author_name,
        files=files,
        first_read_at=_utc(recipient.first_read_at) if recipient else None,
        confirmed_at=_utc(recipient.confirmed_at) if recipient else None,
        confirmed_version=confirmed_ver,
        needs_confirmation=(announcement.label == "must_read" and not is_confirmed),
        created_at=_utc(announcement.created_at),
    )


def _parse_offset(cursor: Optional[str]) -> int:
    if not cursor:
        return 0
    try:
        return max(0, int(decode_cursor(cursor).get("offset", 0)))
    except (TypeError, ValueError):
        return 0


async def list_my_announcements(
    session: AsyncSession,
    actor: Actor,
    *,
    state: ReaderState = "current",
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[ReaderAnnouncementOut]:
    offset = _parse_offset(cursor)

    if state == "past":
        # Past history only includes ended announcements the caller has a recipient row for.
        rows = (
            await session.execute(
                select(Announcement, AnnouncementRecipient)
                .join(
                    AnnouncementRecipient,
                    (AnnouncementRecipient.announcement_id == Announcement.id)
                    & (AnnouncementRecipient.user_id == actor.user_id),
                )
                .where(
                    Announcement.organization_id == actor.organization_id,
                    Announcement.status == "ended",
                )
                .order_by(func.coalesce(Announcement.published_at, Announcement.created_at).desc(), Announcement.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = encode_cursor({"offset": offset + limit}) if has_more else None
        files_map = await _load_files(session, [ann.id for ann, _ in page_rows])
        data = [_serialize_reader(ann, rec, files_map.get(ann.id, [])) for ann, rec in page_rows]
        return PageResponse(data=data, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))

    # Current: filter out people-audience notices without a recipient row (and non-staff rows) in SQL.
    visibility_clauses = [AnnouncementRecipient.id.is_not(None)]
    if actor.user_type in _STAFF_READER_TYPES:
        visibility_clauses.append(Announcement.audience_kind == "everyone")
        if actor.member_unit_ids:
            visibility_clauses.append(Announcement.audience_kind == "units")

    candidates = (
        await session.execute(
            select(
                Announcement.id,
                Announcement.audience_kind,
                Announcement.expanded_unit_ids,
                Announcement.label,
                Announcement.confirm_version,
                Announcement.published_at,
                Announcement.created_at,
                AnnouncementRecipient.id.label("recipient_id"),
                AnnouncementRecipient.confirmed_at,
                AnnouncementRecipient.confirmed_version,
            )
            .outerjoin(
                AnnouncementRecipient,
                (AnnouncementRecipient.announcement_id == Announcement.id)
                & (AnnouncementRecipient.user_id == actor.user_id),
            )
            .where(
                Announcement.organization_id == actor.organization_id,
                Announcement.status == "published",
                or_(*visibility_clauses),
            )
        )
    ).all()

    member_units = actor.member_unit_ids or frozenset()
    visible: list[tuple[int, float, str, uuid.UUID]] = []
    for row in candidates:
        if row.recipient_id is None and row.audience_kind == "units":
            expanded = {uuid.UUID(str(uid)) for uid in (row.expanded_unit_ids or ())}
            if not (member_units & expanded):
                continue
        is_confirmed = (
            row.recipient_id is not None
            and row.confirmed_at is not None
            and row.confirmed_version == row.confirm_version
        )
        if row.label == "must_read" and not is_confirmed:
            priority = 0
        elif row.label == "important":
            priority = 1
        else:
            priority = 2
        published_ts = (_utc(row.published_at) or _utc(row.created_at)).timestamp()
        visible.append((priority, -published_ts, str(row.id), row.id))

    if not visible:
        return PageResponse(data=[], page=PageMeta(next_cursor=None, has_more=False, limit=limit))

    visible.sort()
    slice_items = visible[offset : offset + limit + 1]
    has_more = len(slice_items) > limit
    page_ids = [item[3] for item in slice_items[:limit]]
    next_cursor = encode_cursor({"offset": offset + limit}) if has_more else None
    if not page_ids:
        return PageResponse(data=[], page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))

    announcements_by_id = {
        ann.id: ann
        for ann in (await session.execute(select(Announcement).where(Announcement.id.in_(page_ids)))).scalars().all()
    }
    recipients_by_id = {
        rec.announcement_id: rec
        for rec in (
            await session.execute(
                select(AnnouncementRecipient).where(
                    AnnouncementRecipient.announcement_id.in_(page_ids),
                    AnnouncementRecipient.user_id == actor.user_id,
                )
            )
        ).scalars().all()
    }
    files_map = await _load_files(session, page_ids)
    data = [
        _serialize_reader(announcements_by_id[ann_id], recipients_by_id.get(ann_id), files_map.get(ann_id, []))
        for ann_id in page_ids
        if ann_id in announcements_by_id
    ]
    return PageResponse(data=data, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def get_my_announcement(
    session: AsyncSession, actor: Actor, announcement_id: uuid.UUID
) -> ReaderAnnouncementOut:
    announcement, recipient = await _load_for_reader(session, actor, announcement_id)
    files = (await _load_files(session, [announcement.id])).get(announcement.id, [])
    return _serialize_reader(announcement, recipient, files)


async def _get_or_create_recipient(
    session: AsyncSession,
    announcement_id: uuid.UUID,
    user_id: uuid.UUID,
    now: datetime,
) -> AnnouncementRecipient:
    row = (
        await session.execute(
            select(AnnouncementRecipient).where(
                AnnouncementRecipient.announcement_id == announcement_id,
                AnnouncementRecipient.user_id == user_id,
            )
        )
    ).scalars().first()
    if row is not None:
        return row
    row = AnnouncementRecipient(
        announcement_id=announcement_id,
        user_id=user_id,
        joined_later=True,
        created_at=now,
    )
    session.add(row)
    try:
        await session.flush()
        return row
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(
                select(AnnouncementRecipient).where(
                    AnnouncementRecipient.announcement_id == announcement_id,
                    AnnouncementRecipient.user_id == user_id,
                )
            )
        ).scalars().first()
        if existing is None:
            raise
        return existing


async def mark_read(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> ReaderAnnouncementOut:
    announcement, recipient = await _load_for_reader(session, actor, announcement_id)
    now = datetime.now(timezone.utc)
    if recipient is None:
        recipient = await _get_or_create_recipient(session, announcement.id, actor.user_id, now)
    if recipient.first_read_at is None:
        recipient.first_read_at = now
        await session.commit()
        await session.refresh(recipient)
    files = (await _load_files(session, [announcement.id])).get(announcement.id, [])
    return _serialize_reader(announcement, recipient, files)


async def confirm_read(session: AsyncSession, actor: Actor, announcement_id: uuid.UUID) -> ReaderAnnouncementOut:
    announcement, recipient = await _load_for_reader(session, actor, announcement_id)
    if announcement.label != "must_read":
        raise ValidationFailedError([{"field": "label", "message": "Only must-read announcements ask for confirmation."}])

    already_confirmed = (
        recipient is not None
        and recipient.confirmed_at is not None
        and recipient.confirmed_version == announcement.confirm_version
    )
    if already_confirmed:
        files = (await _load_files(session, [announcement.id])).get(announcement.id, [])
        return _serialize_reader(announcement, recipient, files)

    if announcement.status != "published":
        raise AnnouncementStateError("Cannot confirm an announcement that has already ended.")

    now = datetime.now(timezone.utc)
    if recipient is None:
        recipient = await _get_or_create_recipient(session, announcement.id, actor.user_id, now)
    if recipient.first_read_at is None:
        recipient.first_read_at = now
    recipient.confirmed_at = now
    recipient.confirmed_version = announcement.confirm_version
    await session.commit()
    await session.refresh(recipient)
    files = (await _load_files(session, [announcement.id])).get(announcement.id, [])
    return _serialize_reader(announcement, recipient, files)


async def get_reader_file_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    announcement_id: uuid.UUID,
    file_id: uuid.UUID,
) -> AnnouncementFileLinkOut:
    announcement, _ = await _load_for_reader(session, actor, announcement_id)
    record = await session.get(AnnouncementFile, file_id)
    if record is None or record.announcement_id != announcement.id or record.removed_at is not None:
        raise AnnouncementFileNotFoundError(str(file_id))
    link = await documents.file_link(
        organization_id=actor.organization_id,
        announcement_id=announcement.id,
        document_id=record.document_id,
        for_user_id=actor.user_id,
    )
    if link is None:
        raise AnnouncementFileNotFoundError(str(file_id))
    return AnnouncementFileLinkOut(url=link.url, expires_at=link.expires_at, file_name=record.name)
