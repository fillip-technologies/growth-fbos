"""Tests for announcement_worker: scheduling, withdrawal race, batching, expiry, daily reminders, migration."""

import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import services.announcement_worker as worker
from database.base import Base
from models.announcement import Announcement, AnnouncementRecipient
from models.notification import Delivery, InboxItem, Notification
from services.identity_client import Person
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

SERVICE_DIR = Path(__file__).resolve().parents[1]
AUTHOR_ID = uuid.UUID("30000000-0000-0000-0000-000000000001")


class FakeIdentity:
    def __init__(self, people: list[Person], fail: bool = False) -> None:
        self.people = people
        self.fail = fail

    async def staff_people(self, organization_id: uuid.UUID, unit_ids=None):
        if self.fail:
            from exceptions import PeopleDirectoryUnavailableError
            raise PeopleDirectoryUnavailableError()
        return list(self.people), list(unit_ids or [])


class FakePeople:
    def __init__(self, count: int | None = 0) -> None:
        self.count = count

    async def without_login_count(self, organization_id: uuid.UUID, unit_ids=None):
        return self.count


@pytest_asyncio.fixture
async def sf():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _add_announcement(sf, **overrides) -> Announcement:
    now = datetime.now(timezone.utc)
    fields = {
        "id": uuid.uuid4(),
        "organization_id": TEST_ORG_ID,
        "title": "Notice",
        "message": "Hello",
        "label": "must_read",
        "status": "scheduled",
        "audience_kind": "everyone",
        "audience_unit_ids": [],
        "audience_user_ids": [],
        "expanded_unit_ids": [],
        "publish_at": now - timedelta(minutes=1),
        "author_user_id": AUTHOR_ID,
        "author_name": "Author",
        "created_at": now,
        "updated_at": now,
    }
    fields.update(overrides)
    ann = Announcement(**fields)
    async with sf() as session:
        session.add(ann)
        await session.commit()
    return ann


async def test_scheduled_publishes_once_and_withdrawn_never_goes_out(sf):
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    identity = FakeIdentity([Person(u1, "A"), Person(u2, "B")])
    people = FakePeople(count=2)

    due = await _add_announcement(sf, title="Due")
    withdrawn = await _add_announcement(sf, title="Withdrawn", status="withdrawn")

    # Identity down -> stays scheduled, no recipients created.
    identity.fail = True
    assert await worker.publish_due_scheduled(sf, identity, people) == 0
    async with sf() as session:
        assert (await session.get(Announcement, due.id)).status == "scheduled"

    # Identity back -> publishes due once; withdrawn never publishes.
    identity.fail = False
    assert await worker.publish_due_scheduled(sf, identity, people) == 1
    assert await worker.publish_due_scheduled(sf, identity, people) == 0

    async with sf() as session:
        assert (await session.get(Announcement, due.id)).status == "published"
        assert (await session.get(Announcement, due.id)).without_login_count == 2
        assert (await session.get(Announcement, withdrawn.id)).status == "withdrawn"
        assert (await session.execute(select(InboxItem))).scalars().all().__len__() == 2
        deliveries = (await session.execute(select(Delivery))).scalars().all()
        assert len(deliveries) == 2 and all(d.channel_type == "in_app" for d in deliveries)


async def test_send_batches_over_200_recipients(sf):
    users = [uuid.uuid4() for _ in range(205)]
    now = datetime.now(timezone.utc)
    ann = await _add_announcement(sf, status="published", published_at=now, publish_at=None)
    async with sf() as session:
        for uid in users:
            session.add(AnnouncementRecipient(announcement_id=ann.id, user_id=uid, joined_later=False, created_at=now))
        await session.commit()

    sent = await worker.send_unsent_for_announcement(sf, ann.id, now=now)
    assert sent == 205
    # Running again sends nothing.
    assert await worker.send_unsent_for_announcement(sf, ann.id, now=now) == 0

    async with sf() as session:
        notifs = (await session.execute(select(Notification))).scalars().all()
        assert len(notifs) == 2  # 200 + 5
        inbox = (await session.execute(select(InboxItem))).scalars().all()
        assert len(inbox) == 205


async def test_daily_reminders_respect_day_interval_7_day_cap_confirm_reset_and_end(sf):
    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    unconfirmed_id = uuid.uuid4()
    confirmed_id = uuid.uuid4()
    late_id = uuid.uuid4()

    ann = await _add_announcement(
        sf,
        title="Must read",
        label="must_read",
        status="published",
        published_at=base,
        publish_at=None,
        ends_at=base + timedelta(days=15),
    )
    async with sf() as session:
        session.add_all([
            AnnouncementRecipient(
                announcement_id=ann.id, user_id=unconfirmed_id, joined_later=False, notified_at=base, created_at=base
            ),
            AnnouncementRecipient(
                announcement_id=ann.id,
                user_id=confirmed_id,
                joined_later=False,
                notified_at=base,
                first_read_at=base,
                confirmed_at=base,
                confirmed_version=1,
                created_at=base,
            ),
            AnnouncementRecipient(
                announcement_id=ann.id, user_id=late_id, joined_later=True, notified_at=base, created_at=base
            ),
        ])
        await session.commit()

    # 12 hours later: too soon (< 1 day).
    assert await worker.send_due_reminders(sf, now=base + timedelta(hours=12)) == 0
    # 24 hours later: reminds only unconfirmed original recipient.
    assert await worker.send_due_reminders(sf, now=base + timedelta(days=1)) == 1
    # 30 hours later: too soon since last_reminded_at.
    assert await worker.send_due_reminders(sf, now=base + timedelta(hours=30)) == 0
    # Day 8: past 7-day cap -> stops.
    assert await worker.send_due_reminders(sf, now=base + timedelta(days=8)) == 0

    # Confirm again on day 8 resets the 7-day window and invalidates earlier confirmation!
    async with sf() as session:
        row = await session.get(Announcement, ann.id)
        row.version = 2
        row.confirm_version = 2
        row.confirm_reset_at = base + timedelta(days=8)
        await session.commit()
    assert await worker.send_due_reminders(sf, now=base + timedelta(days=9)) == 2  # both original recipients now unconfirmed

    # Past ends_at -> worker ends notice, and reminders stop.
    assert await worker.end_expired(sf, now=base + timedelta(days=16)) == 1
    async with sf() as session:
        assert (await session.get(Announcement, ann.id)).status == "ended"
    assert await worker.send_due_reminders(sf, now=base + timedelta(days=17)) == 0


def _alembic(db: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db}"}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=SERVICE_DIR, env=env, capture_output=True, text=True, timeout=120
    )


def test_migration_up_down_up_and_over_create_all(tmp_path):
    db = tmp_path / "ann.db"
    assert _alembic(db, "upgrade", "head").returncode == 0
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert {"announcements", "announcement_recipients", "announcement_files"} <= tables

    assert _alembic(db, "downgrade", "-1").returncode == 0
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert not ({"announcements", "announcement_recipients", "announcement_files"} & tables)

    assert _alembic(db, "upgrade", "head").returncode == 0

    # Simulate main.py create_all having already created the tables before alembic upgrade head.
    db2 = tmp_path / "precreated.db"
    assert _alembic(db2, "upgrade", "d4f7b0c53e69").returncode == 0

    async def _create_all():
        eng = create_async_engine(f"sqlite+aiosqlite:///{db2}")
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await eng.dispose()

    import asyncio
    asyncio.run(_create_all())
    assert _alembic(db2, "upgrade", "head").returncode == 0


async def test_publish_due_scheduled_skips_when_audience_changes_during_resolve(sf):
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    unit_a, unit_b = uuid.uuid4(), uuid.uuid4()
    ann = await _add_announcement(
        sf,
        title="Audience race",
        status="scheduled",
        audience_kind="units",
        audience_unit_ids=[str(unit_a)],
    )

    class MutatingIdentity(FakeIdentity):
        def __init__(self) -> None:
            super().__init__([Person(u1, "A"), Person(u2, "B")])
            self.mutated = False

        async def staff_people(self, organization_id: uuid.UUID, unit_ids=None):
            if not self.mutated:
                self.mutated = True
                async with sf() as s:
                    row = await s.get(Announcement, ann.id)
                    row.audience_unit_ids = [str(unit_b)]
                    await s.commit()
            return [Person(u2, "B")] if unit_ids == [unit_b] else [Person(u1, "A")], list(unit_ids or [])

    identity = MutatingIdentity()
    people = FakePeople(count=1)

    # First tick detects stale audience and leaves the notice scheduled with no recipients.
    assert await worker.publish_due_scheduled(sf, identity, people) == 0
    async with sf() as s:
        assert (await s.get(Announcement, ann.id)).status == "scheduled"
        assert (await s.execute(select(AnnouncementRecipient))).scalars().all() == []

    # Second tick publishes with the updated audience (u2 only).
    assert await worker.publish_due_scheduled(sf, identity, people) == 1
    async with sf() as s:
        assert (await s.get(Announcement, ann.id)).status == "published"
        recs = (await s.execute(select(AnnouncementRecipient))).scalars().all()
        assert [r.user_id for r in recs] == [u2]


async def test_scheduled_past_ends_at_ends_without_notifying(sf):
    now = datetime.now(timezone.utc)
    u1 = uuid.uuid4()
    called = False

    class TrackingIdentity(FakeIdentity):
        async def staff_people(self, organization_id: uuid.UUID, unit_ids=None):
            nonlocal called
            called = True
            return await super().staff_people(organization_id, unit_ids)

    # Pre-resolve case: already expired before resolving audience.
    expired_before = await _add_announcement(
        sf,
        title="Expired before",
        status="scheduled",
        publish_at=now - timedelta(hours=2),
        ends_at=now - timedelta(hours=1),
    )
    assert await worker.publish_due_scheduled(sf, TrackingIdentity([]), FakePeople(), now=now) == 0
    assert not called
    async with sf() as s:
        row = await s.get(Announcement, expired_before.id)
        assert row.status == "ended"
        assert row.ended_at is not None
        assert (await s.execute(select(AnnouncementRecipient))).scalars().all() == []
        assert (await s.execute(select(Notification))).scalars().all() == []

    # Post-lock case: ends_at moves into the past while resolving audience.
    expired_during = await _add_announcement(
        sf,
        title="Expired during",
        status="scheduled",
        publish_at=now - timedelta(minutes=5),
        ends_at=now + timedelta(hours=1),
    )

    class ExpireDuringIdentity(FakeIdentity):
        async def staff_people(self, organization_id: uuid.UUID, unit_ids=None):
            async with sf() as s:
                row = await s.get(Announcement, expired_during.id)
                row.ends_at = now - timedelta(seconds=1)
                await s.commit()
            return [Person(u1, "A")], []

    assert await worker.publish_due_scheduled(sf, ExpireDuringIdentity([]), FakePeople(), now=now) == 0
    async with sf() as s:
        row = await s.get(Announcement, expired_during.id)
        assert row.status == "ended"
        assert (await s.execute(select(AnnouncementRecipient))).scalars().all() == []
        assert (await s.execute(select(Notification))).scalars().all() == []


async def test_send_and_remind_skip_withdrawn_or_ended_and_keep_body_neutral(sf):
    now = datetime.now(timezone.utc)
    u1 = uuid.uuid4()
    secret_msg = "TOP_SECRET_MESSAGE_12345"

    withdrawn = await _add_announcement(
        sf, title="Withdrawn", message=secret_msg, status="withdrawn", published_at=now, publish_at=None
    )
    ended = await _add_announcement(
        sf, title="Ended", message=secret_msg, status="ended", published_at=now, publish_at=None
    )
    live = await _add_announcement(
        sf, title="Live", message=secret_msg, label="must_read", status="published", published_at=now, publish_at=None
    )
    async with sf() as s:
        for ann in (withdrawn, ended, live):
            s.add(AnnouncementRecipient(announcement_id=ann.id, user_id=u1, joined_later=False, created_at=now))
        await s.commit()

    assert await worker.send_unsent_for_announcement(sf, withdrawn.id, now=now) == 0
    assert await worker.send_unsent_for_announcement(sf, ended.id, now=now) == 0
    assert await worker.send_unsent_for_announcement(sf, live.id, now=now) == 1
    assert await worker.send_due_reminders(sf, now=now + timedelta(days=1)) == 1

    async with sf() as s:
        notifs = (await s.execute(select(Notification))).scalars().all()
        assert len(notifs) == 2
        assert all(n.subject_id == live.id for n in notifs)
        assert all(secret_msg not in (n.body or "") and secret_msg not in str(n.data or {}) for n in notifs)


async def test_worker_logs_and_isolates_per_notice_errors(sf, monkeypatch, caplog):
    import logging
    from exceptions import PeopleDirectoryUnavailableError
    from pydantic import ValidationError

    now = datetime.now(timezone.utc)
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    caplog.set_level(logging.WARNING, logger="communication.announcement_worker")

    # 1. send_all_unsent: one notice triggers ValidationError, second still sends.
    bad_send = await _add_announcement(
        sf, title="Bad send", label="info", status="published", published_at=now, publish_at=None
    )
    good_send = await _add_announcement(
        sf, title="Good send", label="info", status="published", published_at=now, publish_at=None
    )
    async with sf() as s:
        for ann in (bad_send, good_send):
            s.add(AnnouncementRecipient(announcement_id=ann.id, user_id=u1, joined_later=False, created_at=now))
        await s.commit()

    orig_send_one = worker.send_unsent_for_announcement

    async def flaky_send(factory, ann_id, now=None):
        if ann_id == bad_send.id:
            try:
                worker.NotificationCreate(organization_id=TEST_ORG_ID, event_type="", title="")
            except ValidationError:
                raise
        return await orig_send_one(factory, ann_id, now=now)

    monkeypatch.setattr(worker, "send_unsent_for_announcement", flaky_send)
    assert await worker.send_all_unsent(sf, now=now) == 1
    assert any(str(bad_send.id) in rec.message for rec in caplog.records)
    monkeypatch.setattr(worker, "send_unsent_for_announcement", orig_send_one)

    # 2. publish_due_scheduled: one notice raises ValueError, second still publishes.
    bad_pub = await _add_announcement(
        sf, title="Bad pub", label="info", status="scheduled", publish_at=now - timedelta(minutes=1)
    )
    good_pub = await _add_announcement(
        sf, title="Good pub", label="info", status="scheduled", publish_at=now - timedelta(minutes=1)
    )

    # Trigger ValueError via invalid audience_user_ids on bad_pub only.
    async with sf() as s:
        row = await s.get(Announcement, bad_pub.id)
        row.audience_kind = "people"
        row.audience_user_ids = ["not-a-uuid"]
        await s.commit()
    assert await worker.publish_due_scheduled(sf, FakeIdentity([Person(u2, "B")]), FakePeople(), now=now) == 1
    async with sf() as s:
        assert (await s.get(Announcement, bad_pub.id)).status == "scheduled"
        assert (await s.get(Announcement, good_pub.id)).status == "published"

    # 3. send_due_reminders: one notice triggers CommunicationServiceError, second still reminds.
    bad_rem = await _add_announcement(
        sf, title="Bad rem", label="must_read", status="published", published_at=now, publish_at=None
    )
    good_rem = await _add_announcement(
        sf, title="Good rem", label="must_read", status="published", published_at=now, publish_at=None
    )
    async with sf() as s:
        for ann in (bad_rem, good_rem):
            s.add(AnnouncementRecipient(
                announcement_id=ann.id, user_id=u1, joined_later=False, notified_at=now, created_at=now
            ))
        await s.commit()

    orig_create = worker.notification_service.create_notification

    async def flaky_create(session, payload):
        if payload.subject and payload.subject.id == bad_rem.id:
            raise PeopleDirectoryUnavailableError()
        return await orig_create(session, payload)

    monkeypatch.setattr(worker.notification_service, "create_notification", flaky_create)
    assert await worker.send_due_reminders(sf, now=now + timedelta(days=1)) == 1
    assert any(str(bad_rem.id) in rec.message for rec in caplog.records)


async def test_max_length_title_and_205_recipients_fit_notification_limits(sf):
    now = datetime.now(timezone.utc)
    max_title = "T" * 200
    ann = await _add_announcement(
        sf, title=max_title, label="must_read", status="published", published_at=now, publish_at=None
    )
    async with sf() as s:
        for _ in range(205):
            s.add(AnnouncementRecipient(announcement_id=ann.id, user_id=uuid.uuid4(), joined_later=False, created_at=now))
        await s.commit()

    assert await worker.send_unsent_for_announcement(sf, ann.id, now=now) == 205
    assert await worker.send_due_reminders(sf, now=now + timedelta(days=1)) == 205
