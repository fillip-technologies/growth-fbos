"""
Background worker for company announcements.

Started in main.py's lifespan under the same `channel_worker_interval_seconds > 0` guard as
`channel_worker.py` (environments share one database). Each tick:
1. Ends published announcements past `ends_at`.
2. Publishes due scheduled announcements (resolving audience over the network BEFORE opening
   the write transaction; if Identity is down the notice stays scheduled and is retried next tick).
3. Sends unsent recipient rows in batches of 200 using FOR UPDATE SKIP LOCKED, calling
   `notification_service.create_notification` and setting `notified_at` in the same transaction.
4. Sends daily reminders for `must_read` announcements without a valid confirmation, stopping
   after 7 days from publish (or from the last edit requesting confirmation again).
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from pydantic import ValidationError
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.notification_service as notification_service
from exceptions import CommunicationServiceError
from models.announcement import Announcement, AnnouncementRecipient
from schemas.notifications import NotificationCreate, SubjectInput
from services.identity_client import IdentityClient
from services.local_time import as_utc
from services.people_client import PeopleClient

logger = logging.getLogger("communication.announcement_worker")

PUBLISHED_EVENT = "communication.announcement.published.v1"
REMINDER_EVENT = "communication.announcement.reminder.v1"
ANNOUNCEMENT_SUBJECT = "communication.announcement"
# Neutral inbox body so withdrawn announcements never leak message text via notification rows.
PUBLISHED_BODY = "A new announcement has been posted."

SEND_BATCH_SIZE = 200
DAILY_REMINDER_INTERVAL = timedelta(days=1)
MAX_REMINDER_WINDOW = timedelta(days=7)
MANUAL_REMINDER_COOLDOWN = timedelta(hours=1)

_WORKER_RECOVERABLE_ERRORS = (SQLAlchemyError, CommunicationServiceError, ValidationError, ValueError)


def _urgency_for(label: str) -> str:
    return "high" if label in ("important", "must_read") else "normal"


def audience_key(
    audience_kind: str,
    audience_unit_ids: Optional[list],
    audience_user_ids: Optional[list],
) -> tuple[str, frozenset[str], frozenset[str]]:
    return (
        audience_kind,
        frozenset(str(uid) for uid in (audience_unit_ids or ())),
        frozenset(str(uid) for uid in (audience_user_ids or ())),
    )


async def lock_announcement(
    session: AsyncSession,
    announcement_id: uuid.UUID,
    *,
    organization_id: Optional[uuid.UUID] = None,
) -> Optional[Announcement]:
    """Re-load an announcement row under FOR UPDATE, bypassing stale ORM state."""
    query = (
        select(Announcement)
        .where(Announcement.id == announcement_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if organization_id is not None:
        query = query.where(Announcement.organization_id == organization_id)
    return (await session.execute(query)).scalars().first()


async def send_unsent_for_announcement(
    session_factory: async_sessionmaker[AsyncSession],
    announcement_id: uuid.UUID,
    now: Optional[datetime] = None,
) -> int:
    """Send all unsent original recipients for one published announcement in batches of 200."""
    total_sent = 0
    while True:
        moment = now or datetime.now(timezone.utc)
        async with session_factory() as session:
            announcement = await lock_announcement(session, announcement_id)
            if announcement is None or announcement.status != "published":
                return total_sent

            rows = list(
                (
                    await session.execute(
                        select(AnnouncementRecipient)
                        .where(
                            AnnouncementRecipient.announcement_id == announcement_id,
                            AnnouncementRecipient.joined_later.is_(False),
                            AnnouncementRecipient.notified_at.is_(None),
                        )
                        .order_by(AnnouncementRecipient.id)
                        .limit(SEND_BATCH_SIZE)
                        .with_for_update(skip_locked=True)
                    )
                ).scalars().all()
            )
            if not rows:
                return total_sent

            user_ids = [row.user_id for row in rows]
            payload = NotificationCreate(
                organization_id=announcement.organization_id,
                recipient_user_ids=user_ids,
                event_type=PUBLISHED_EVENT,
                title=announcement.title,
                body=PUBLISHED_BODY,
                action_url=f"/announcements/{announcement.id}",
                subject=SubjectInput(type=ANNOUNCEMENT_SUBJECT, id=announcement.id),
                urgency=_urgency_for(announcement.label),
                source_event_id=uuid.uuid4(),
                data={
                    "announcement_title": announcement.title,
                    "announcement_label": announcement.label,
                    "link": f"/announcements/{announcement.id}",
                },
            )
            await notification_service.create_notification(session, payload)
            row_ids = [row.id for row in rows]
            await session.execute(
                update(AnnouncementRecipient)
                .where(AnnouncementRecipient.id.in_(row_ids))
                .values(notified_at=moment)
            )
            await session.commit()
            total_sent += len(rows)


async def send_all_unsent(
    session_factory: async_sessionmaker[AsyncSession],
    now: Optional[datetime] = None,
) -> int:
    """Finish sending any unsent rows for all published announcements."""
    async with session_factory() as session:
        announcement_ids = list(
            (
                await session.execute(
                    select(Announcement.id)
                    .join(AnnouncementRecipient, AnnouncementRecipient.announcement_id == Announcement.id)
                    .where(
                        Announcement.status == "published",
                        AnnouncementRecipient.joined_later.is_(False),
                        AnnouncementRecipient.notified_at.is_(None),
                    )
                    .distinct()
                )
            ).scalars().all()
        )
    sent = 0
    for announcement_id in announcement_ids:
        try:
            sent += await send_unsent_for_announcement(session_factory, announcement_id, now=now)
        except _WORKER_RECOVERABLE_ERRORS as exc:
            logger.warning("Announcement %s send failed: %s", announcement_id, exc)
    return sent


async def end_expired(
    session_factory: async_sessionmaker[AsyncSession],
    now: Optional[datetime] = None,
) -> int:
    moment = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        result = await session.execute(
            update(Announcement)
            .where(
                Announcement.status == "published",
                Announcement.ends_at.is_not(None),
                Announcement.ends_at <= moment,
            )
            .values(status="ended", ended_at=moment, updated_at=moment)
        )
        await session.commit()
        return result.rowcount or 0


async def resolve_audience(
    identity: IdentityClient,
    people: PeopleClient,
    organization_id: uuid.UUID,
    audience_kind: str,
    audience_unit_ids: list[str],
    audience_user_ids: list[str],
) -> tuple[list[uuid.UUID], list[uuid.UUID], Optional[int]]:
    if audience_kind == "everyone":
        staff, _ = await identity.staff_people(organization_id, None)
        recipient_ids = [person.id for person in staff]
        expanded_units: list[uuid.UUID] = []
        without_login = await people.without_login_count(organization_id, None)
    elif audience_kind == "units":
        unit_uuids = [uuid.UUID(uid) for uid in audience_unit_ids]
        staff, expanded_units = await identity.staff_people(organization_id, unit_uuids)
        recipient_ids = [person.id for person in staff]
        without_login = await people.without_login_count(organization_id, expanded_units)
    else:
        staff, _ = await identity.staff_people(organization_id, None)
        active_staff_ids = {person.id for person in staff}
        chosen = list(dict.fromkeys(uuid.UUID(uid) for uid in audience_user_ids))
        recipient_ids = [uid for uid in chosen if uid in active_staff_ids]
        expanded_units = []
        without_login = None
    return list(dict.fromkeys(recipient_ids)), expanded_units, without_login


async def publish_due_scheduled(
    session_factory: async_sessionmaker[AsyncSession],
    identity: IdentityClient,
    people: PeopleClient,
    now: Optional[datetime] = None,
) -> int:
    moment = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        due = list(
            (
                await session.execute(
                    select(
                        Announcement.id,
                        Announcement.organization_id,
                        Announcement.audience_kind,
                        Announcement.audience_unit_ids,
                        Announcement.audience_user_ids,
                        Announcement.ends_at,
                    ).where(
                        Announcement.status == "scheduled",
                        Announcement.publish_at.is_not(None),
                        Announcement.publish_at <= moment,
                    )
                )
            ).all()
        )

    published_count = 0
    for ann_id, org_id, kind, raw_units, raw_users, raw_ends_at in due:
        try:
            ends_at_utc = as_utc(raw_ends_at)
            if ends_at_utc is not None and ends_at_utc <= moment:
                async with session_factory() as session:
                    await session.execute(
                        update(Announcement)
                        .where(
                            Announcement.id == ann_id,
                            Announcement.organization_id == org_id,
                            Announcement.status == "scheduled",
                            Announcement.ends_at.is_not(None),
                            Announcement.ends_at <= moment,
                        )
                        .values(status="ended", ended_at=moment, updated_at=moment)
                    )
                    await session.commit()
                continue

            unit_list = list(raw_units or ())
            user_list = list(raw_users or ())
            expected_audience = audience_key(kind, unit_list, user_list)
            recipient_ids, expanded_units, without_login = await resolve_audience(
                identity, people, org_id, kind, unit_list, user_list
            )
            async with session_factory() as session:
                locked = await lock_announcement(session, ann_id, organization_id=org_id)
                if locked is None or locked.status != "scheduled":
                    await session.rollback()
                    continue
                locked_ends_at = as_utc(locked.ends_at)
                if locked_ends_at is not None and locked_ends_at <= moment:
                    locked.status = "ended"
                    locked.ended_at = moment
                    locked.updated_at = moment
                    await session.commit()
                    continue
                if audience_key(locked.audience_kind, locked.audience_unit_ids, locked.audience_user_ids) != expected_audience:
                    # Audience changed while resolving over the network; leave it for the next tick.
                    await session.rollback()
                    continue
                locked.status = "published"
                locked.published_at = moment
                locked.expanded_unit_ids = [str(uid) for uid in expanded_units]
                locked.without_login_count = without_login
                locked.updated_at = moment
                for user_id in recipient_ids:
                    session.add(
                        AnnouncementRecipient(
                            announcement_id=ann_id,
                            user_id=user_id,
                            joined_later=False,
                            notified_at=None,
                            created_at=moment,
                        )
                    )
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    continue
            published_count += 1
            await send_unsent_for_announcement(session_factory, ann_id, now=moment)
        except _WORKER_RECOVERABLE_ERRORS as exc:
            logger.warning("Scheduled announcement %s not published this run: %s", ann_id, exc)
    return published_count


async def send_due_reminders(
    session_factory: async_sessionmaker[AsyncSession],
    now: Optional[datetime] = None,
) -> int:
    """Daily reminders for published must_read announcements, up to 7 days from publish/confirm reset."""
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - DAILY_REMINDER_INTERVAL
    async with session_factory() as session:
        candidates = list(
            (
                await session.execute(
                    select(Announcement).where(
                        Announcement.status == "published",
                        Announcement.label == "must_read",
                    )
                )
            ).scalars().all()
        )

    total_reminded = 0
    for ann in candidates:
        window_start = as_utc(ann.confirm_reset_at or ann.published_at)
        if window_start is None or moment > window_start + MAX_REMINDER_WINDOW:
            continue
        try:
            while True:
                async with session_factory() as session:
                    current = await lock_announcement(session, ann.id)
                    if current is None or current.status != "published" or current.label != "must_read":
                        break
                    current_window_start = as_utc(current.confirm_reset_at or current.published_at)
                    if current_window_start is None or moment > current_window_start + MAX_REMINDER_WINDOW:
                        break
                    rows = list(
                        (
                            await session.execute(
                                select(AnnouncementRecipient)
                                .where(
                                    AnnouncementRecipient.announcement_id == ann.id,
                                    AnnouncementRecipient.joined_later.is_(False),
                                    AnnouncementRecipient.notified_at.is_not(None),
                                    or_(
                                        AnnouncementRecipient.confirmed_version.is_(None),
                                        AnnouncementRecipient.confirmed_version < current.confirm_version,
                                    ),
                                    func.coalesce(
                                        AnnouncementRecipient.last_reminded_at,
                                        AnnouncementRecipient.notified_at,
                                    )
                                    <= cutoff,
                                )
                                .order_by(AnnouncementRecipient.id)
                                .limit(SEND_BATCH_SIZE)
                                .with_for_update(skip_locked=True)
                            )
                        ).scalars().all()
                    )
                    if not rows:
                        break
                    user_ids = [row.user_id for row in rows]
                    payload = NotificationCreate(
                        organization_id=current.organization_id,
                        recipient_user_ids=user_ids,
                        event_type=REMINDER_EVENT,
                        title=current.title,
                        body=f"Please read and confirm: {current.title}",
                        action_url=f"/announcements/{current.id}",
                        subject=SubjectInput(type=ANNOUNCEMENT_SUBJECT, id=current.id),
                        urgency="high",
                        source_event_id=uuid.uuid4(),
                        data={
                            "announcement_title": current.title,
                            "announcement_label": current.label,
                            "link": f"/announcements/{current.id}",
                        },
                    )
                    await notification_service.create_notification(session, payload)
                    await session.execute(
                        update(AnnouncementRecipient)
                        .where(AnnouncementRecipient.id.in_([row.id for row in rows]))
                        .values(last_reminded_at=moment)
                    )
                    await session.commit()
                    total_reminded += len(rows)
        except _WORKER_RECOVERABLE_ERRORS as exc:
            logger.warning("Reminder run failed for announcement %s: %s", ann.id, exc)
    return total_reminded


async def run_once(
    session_factory: async_sessionmaker[AsyncSession],
    identity: IdentityClient,
    people: PeopleClient,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    ended = await end_expired(session_factory, now=now)
    published = await publish_due_scheduled(session_factory, identity, people, now=now)
    sent = await send_all_unsent(session_factory, now=now)
    reminded = await send_due_reminders(session_factory, now=now)
    return {"ended": ended, "published": published, "sent": sent, "reminded": reminded}


async def run_worker(
    session_factory: async_sessionmaker[AsyncSession],
    identity: IdentityClient,
    people: PeopleClient,
    interval_seconds: int,
) -> None:
    logger.info("Announcement worker on: checking every %d s", interval_seconds)
    while True:
        try:
            await run_once(session_factory, identity, people)
        except _WORKER_RECOVERABLE_ERRORS as exc:
            logger.warning("Announcement worker run skipped: %s", exc)
        await asyncio.sleep(interval_seconds)


def _report_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Announcement worker stopped", exc_info=task.exception())


def start_worker(
    session_factory: async_sessionmaker[AsyncSession],
    identity: IdentityClient,
    people: PeopleClient,
    interval_seconds: int,
) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run_worker(session_factory, identity, people, interval_seconds))
    task.add_done_callback(_report_stopped)
    return task
