"""Comprehensive tests for company announcements: permissions, reach, audience, edits, files, reminders, locks."""

import asyncio
import base64
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import permissions
import services.announcement_worker as announcement_worker
import services.announcements as announcements_service
import services.local_time as local_time
import services.notification_settings as notification_settings
from database.base import Base
from dependencies import (
    get_actor_with_units,
    get_db_session,
    get_documents_client,
    get_identity_client,
    get_people_client,
    get_session_factory,
)
from main import app
from models.announcement import Announcement, AnnouncementRecipient
from models.notification import Delivery, InboxItem, Notification, NotificationRule
from services.audit_client import audit_client
from services.documents_client import FileLink, StoredDocument
from services.identity_client import Actor, IdentityClient, Person
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")

UNIT_ROOT = uuid.UUID("10000000-0000-0000-0000-000000000001")
UNIT_ENG = uuid.UUID("10000000-0000-0000-0000-000000000002")
UNIT_BE = uuid.UUID("10000000-0000-0000-0000-000000000003")
UNIT_SALES = uuid.UUID("10000000-0000-0000-0000-000000000004")

ADMIN_ID = uuid.UUID("20000000-0000-0000-0000-000000000001")
AUTHOR_A = uuid.UUID("20000000-0000-0000-0000-000000000002")
AUTHOR_B = uuid.UUID("20000000-0000-0000-0000-000000000003")
ENG_EMP = uuid.UUID("20000000-0000-0000-0000-000000000004")
BE_EMP = uuid.UUID("20000000-0000-0000-0000-000000000005")
SALES_EMP = uuid.UUID("20000000-0000-0000-0000-000000000006")
LATE_JOINER = uuid.UUID("20000000-0000-0000-0000-000000000007")
MANAGER_ID = uuid.UUID("20000000-0000-0000-0000-000000000008")
OUTSIDER_ID = uuid.UUID("20000000-0000-0000-0000-000000000099")

PDF_BYTES = b"%PDF-1.7\nhello announcement\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class StubIdentity:
    def __init__(self) -> None:
        self.people_by_id = {
            ADMIN_ID: Person(id=ADMIN_ID, name="Admin"),
            AUTHOR_A: Person(id=AUTHOR_A, name="Author A"),
            AUTHOR_B: Person(id=AUTHOR_B, name="Author B"),
            ENG_EMP: Person(id=ENG_EMP, name="Eng Emp"),
            BE_EMP: Person(id=BE_EMP, name="BE Emp"),
            SALES_EMP: Person(id=SALES_EMP, name="Sales Emp"),
            MANAGER_ID: Person(id=MANAGER_ID, name="Manager"),
        }
        self.unit_members = {
            UNIT_ENG: [AUTHOR_A, ENG_EMP, BE_EMP],
            UNIT_BE: [BE_EMP],
            UNIT_SALES: [SALES_EMP],
            UNIT_ROOT: [ADMIN_ID, AUTHOR_A, AUTHOR_B, ENG_EMP, BE_EMP, SALES_EMP, MANAGER_ID],
        }
        self.expanded = {
            UNIT_ENG: [UNIT_ENG, UNIT_BE],
            UNIT_BE: [UNIT_BE],
            UNIT_SALES: [UNIT_SALES],
            UNIT_ROOT: [UNIT_ROOT, UNIT_ENG, UNIT_BE, UNIT_SALES],
        }
        self.timezones = {TEST_ORG_ID: "Asia/Kolkata"}
        self.fail_staff = False

    async def staff_people(self, organization_id: uuid.UUID, unit_ids=None):
        if self.fail_staff:
            from exceptions import PeopleDirectoryUnavailableError
            raise PeopleDirectoryUnavailableError()
        if organization_id != TEST_ORG_ID:
            return [], []
        if not unit_ids:
            return list(self.people_by_id.values()), []
        expanded: list[uuid.UUID] = []
        ids: list[uuid.UUID] = []
        for uid in unit_ids:
            for e in self.expanded.get(uid, [uid]):
                if e not in expanded:
                    expanded.append(e)
            for pid in self.unit_members.get(uid, []):
                if pid not in ids:
                    ids.append(pid)
        return [self.people_by_id[pid] for pid in ids if pid in self.people_by_id], expanded

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {uid: self.people_by_id[uid].name for uid in user_ids if uid in self.people_by_id}

    async def organization_timezones(self) -> dict[uuid.UUID, str]:
        return dict(self.timezones)


class StubPeople:
    def __init__(self, count: Optional[int] = 3) -> None:
        self.count = count

    async def without_login_count(self, organization_id: uuid.UUID, unit_ids=None) -> Optional[int]:
        return self.count


class StubDocuments:
    def __init__(self) -> None:
        self.stored: dict[uuid.UUID, bytes] = {}

    async def store_file(self, organization_id, owner_user_id, announcement_id, file_name, mime_type, content):
        doc_id = uuid.uuid4()
        self.stored[doc_id] = content
        return StoredDocument(document_id=doc_id, file_name=file_name, mime_type=mime_type, size_bytes=len(content))

    async def file_link(self, organization_id, announcement_id, document_id, for_user_id):
        if document_id not in self.stored:
            return None
        return FileLink(
            url=f"https://files.example.test/{document_id}?sig=ok",
            expires_at="2026-12-24T12:01:00Z",
            file_name="file.pdf",
        )


def _actor(
    user_id: uuid.UUID,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_type: str = "employee",
    name: str = "User",
    perms: frozenset[str] = frozenset(),
    own_only: frozenset[str] = frozenset(),
    unit_scopes: Optional[dict[str, frozenset[uuid.UUID]]] = None,
    member_units: Optional[frozenset[uuid.UUID]] = None,
    is_superuser: bool = False,
) -> Actor:
    return Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type=user_type,
        name=name,
        is_superuser=is_superuser,
        permissions=perms,
        own_records_only=own_only,
        unit_scopes=unit_scopes,
        member_unit_ids=member_units,
    )


@pytest_asyncio.fixture
async def env(tmp_path):
    local_time.clear_cache()
    # Use a file-backed SQLite DB so concurrent sessions (e.g. background send + HTTP request)
    # get independent connections instead of sharing one StaticPool :memory: connection.
    db_file = tmp_path / "announcements.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", connect_args={"timeout": 30})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    identity = StubIdentity()
    people = StubPeople(count=4)
    documents = StubDocuments()
    current: dict[str, Actor] = {
        "actor": _actor(
            ADMIN_ID,
            user_type="client_admin",
            name="Admin",
            perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE}),
            is_superuser=True,
        )
    }

    async def override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_actor_with_units] = lambda: current["actor"]
    app.dependency_overrides[get_identity_client] = lambda: identity
    app.dependency_overrides[get_people_client] = lambda: people
    app.dependency_overrides[get_documents_client] = lambda: documents

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield {
            "client": client,
            "session_factory": session_factory,
            "identity": identity,
            "people": people,
            "documents": documents,
            "set_actor": lambda a: current.__setitem__("actor", a),
        }

    # Wait for any background send tasks scheduled during the test.
    if announcements_service._background_tasks:
        await asyncio.gather(*list(announcements_service._background_tasks), return_exceptions=True)
    app.dependency_overrides.clear()
    await engine.dispose()
    local_time.clear_cache()


async def _drain_sends() -> None:
    if announcements_service._background_tasks:
        await asyncio.gather(*list(announcements_service._background_tasks), return_exceptions=True)


async def test_permission_reach_unit_vs_company_and_own_only(env):
    c = env["client"]
    set_actor = env["set_actor"]

    # Unit-scoped poster covering ENG + BE.
    unit_poster = _actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_ENG, UNIT_BE})},
        member_units=frozenset({UNIT_ENG}),
    )
    set_actor(unit_poster)

    # Everyone is forbidden for unit-scoped poster.
    res = await c.post(f"{BASE}/announcements", json={
        "title": "All hands", "message": "Hi everyone", "audience_kind": "everyone"
    })
    assert res.status_code == 403

    # Other unit (SALES) is forbidden.
    res = await c.post(f"{BASE}/announcements", json={
        "title": "Sales only", "message": "Hi", "audience_kind": "units", "audience_unit_ids": [str(UNIT_SALES)]
    })
    assert res.status_code == 403

    # People outside scope (SALES_EMP) is forbidden.
    res = await c.post(f"{BASE}/announcements", json={
        "title": "Pick", "message": "Hi", "audience_kind": "people", "audience_user_ids": [str(SALES_EMP)]
    })
    assert res.status_code == 403

    # People inside scope (BE_EMP) is allowed.
    res = await c.post(f"{BASE}/announcements", json={
        "title": "BE note", "message": "Hi BE", "audience_kind": "people", "audience_user_ids": [str(BE_EMP)]
    })
    assert res.status_code == 201, res.text

    # Own unit is allowed.
    draft_res = await c.post(f"{BASE}/announcements", json={
        "title": "Eng update", "message": "Standup moved", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })
    assert draft_res.status_code == 201, draft_res.text
    draft_id = draft_res.json()["id"]

    # Reach is checked AGAIN at publish: shrink poster's scope to BE only -> publishing ENG draft fails 403.
    set_actor(_actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_BE})},
    ))
    assert (await c.post(f"{BASE}/announcements/{draft_id}/publish")).status_code == 403

    # Own-records-only grant gives no posting right.
    set_actor(_actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        own_only=frozenset({permissions.ANNOUNCEMENT_POST}),
    ))
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Nope", "message": "Nope", "audience_kind": "everyone"
    })).status_code == 403
    assert (await c.post(f"{BASE}/announcements/{draft_id}/publish")).status_code == 403

    # Another author without manage gets 404.
    set_actor(_actor(AUTHOR_B, perms=frozenset({permissions.ANNOUNCEMENT_POST})))
    assert (await c.get(f"{BASE}/announcements/{draft_id}")).status_code == 404
    assert (await c.post(f"{BASE}/announcements/{draft_id}/publish")).status_code == 404

    # Manager can view and act on anyone's notice in org.
    set_actor(_actor(MANAGER_ID, perms=frozenset({permissions.ANNOUNCEMENT_MANAGE})))
    assert (await c.get(f"{BASE}/announcements/{draft_id}")).status_code == 200

    # Author who lost `post` cannot mutate own notice even if granted something else -> 403.
    set_actor(_actor(AUTHOR_A, perms=frozenset()))
    assert (await c.patch(f"{BASE}/announcements/{draft_id}", json={"title": "Edited"})).status_code == 403


async def test_publish_double_publish_double_send_and_people_down(env):
    c = env["client"]
    sf = env["session_factory"]
    env["people"].count = None  # Simulate People unreachable: publish must still succeed!

    draft = (await c.post(f"{BASE}/announcements", json={
        "title": "Ethnic day", "message": "Optional tomorrow", "label": "info", "audience_kind": "everyone"
    })).json()
    assert draft["status"] == "draft"

    pub1 = await c.post(f"{BASE}/announcements/{draft['id']}/publish")
    assert pub1.status_code == 200, pub1.text
    assert pub1.json()["status"] == "published"
    assert pub1.json()["without_login_count"] is None
    await _drain_sends()

    # Double publish is harmless and idempotent.
    pub2 = await c.post(f"{BASE}/announcements/{draft['id']}/publish")
    assert pub2.status_code == 200
    assert pub2.json()["status"] == "published"
    await _drain_sends()

    # Running send twice more notifies nobody twice.
    extra = await announcement_worker.send_unsent_for_announcement(sf, uuid.UUID(draft["id"]))
    assert extra == 0

    async with sf() as session:
        recs = (await session.execute(
            select(AnnouncementRecipient).where(AnnouncementRecipient.announcement_id == uuid.UUID(draft["id"]))
        )).scalars().all()
        assert len(recs) == len(env["identity"].people_by_id)
        assert ADMIN_ID in {r.user_id for r in recs}  # author included when in audience
        inbox = (await session.execute(select(InboxItem))).scalars().all()
        assert len(inbox) == len(recs)
        assert len({item.user_id for item in inbox}) == len(recs)
        deliveries = (await session.execute(select(Delivery))).scalars().all()
        assert all(d.channel_type == "in_app" for d in deliveries)


async def test_late_joiner_visibility_and_exclusion_from_counts_and_reminders(env):
    c = env["client"]
    set_actor = env["set_actor"]

    created = (await c.post(f"{BASE}/announcements", json={
        "title": "Eng Policy", "message": "Please confirm", "label": "must_read",
        "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)],
    })).json()
    pub = await c.post(f"{BASE}/announcements/{created['id']}/publish")
    assert pub.status_code == 200
    assert set(pub.json()["expanded_unit_ids"]) == {str(UNIT_ENG), str(UNIT_BE)}
    await _drain_sends()

    # Someone who joins BE later sees it via member_unit_ids.
    set_actor(_actor(LATE_JOINER, member_units=frozenset({UNIT_BE})))
    mine = await c.get(f"{BASE}/me/announcements?state=current")
    assert mine.status_code == 200
    assert [a["id"] for a in mine.json()["data"]] == [created["id"]]
    # Reader response never contains audience lists or counts.
    item = mine.json()["data"][0]
    for forbidden in ("audience_kind", "audience_unit_ids", "audience_user_ids", "expanded_unit_ids", "totals", "without_login_count"):
        assert forbidden not in item

    # Read and confirm creates a row marked joined_later=True.
    confirmed = await c.post(f"{BASE}/me/announcements/{created['id']}/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["first_read_at"] is not None
    assert confirmed.json()["confirmed_at"] is not None

    # Repeat confirm is harmless.
    again = await c.post(f"{BASE}/me/announcements/{created['id']}/confirm")
    assert again.status_code == 200

    # Author totals and reader lists exclude the late joiner (totals are 3 original: AUTHOR_A, ENG_EMP, BE_EMP).
    set_actor(_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
    readers = await c.get(f"{BASE}/announcements/{created['id']}/readers?filter=unread")
    assert readers.status_code == 200
    assert readers.json()["totals"] == {"recipients": 3, "read": 0, "confirmed": 0}
    assert LATE_JOINER not in {uuid.UUID(r["user_id"]) for r in readers.json()["data"]}

    # Outsider outside ENG/BE gets 404.
    set_actor(_actor(SALES_EMP, member_units=frozenset({UNIT_SALES})))
    assert (await c.get(f"{BASE}/me/announcements/{created['id']}")).status_code == 404


async def test_edit_published_confirm_again_end_withdraw_and_second_org(env):
    c = env["client"]
    set_actor = env["set_actor"]
    audit_calls = []
    orig_record = audit_client.record
    audit_client.record = lambda org, **kw: audit_calls.append((org, kw))
    try:
        created = (await c.post(f"{BASE}/announcements", json={
            "title": "Rules", "message": "Read <b>plain</b>", "label": "must_read",
            "audience_kind": "everyone",
        })).json()
        await c.post(f"{BASE}/announcements/{created['id']}/publish")
        await _drain_sends()

        # Confirm by ENG_EMP
        set_actor(_actor(ENG_EMP))
        conf = await c.post(f"{BASE}/me/announcements/{created['id']}/confirm")
        assert conf.status_code == 200
        assert conf.json()["needs_confirmation"] is False
        assert conf.json()["message"] == "Read <b>plain</b>"  # plain text preserved as-is

        # Admin edits without confirm_again -> confirmation remains valid, version=2, edited_at set.
        set_actor(_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
        bad_aud = await c.patch(f"{BASE}/announcements/{created['id']}", json={"audience_kind": "units"})
        assert bad_aud.status_code == 422

        ed1 = await c.patch(f"{BASE}/announcements/{created['id']}", json={"title": "Rules v2", "confirm_again": False})
        assert ed1.status_code == 200
        assert ed1.json()["version"] == 2
        assert ed1.json()["edited_at"] is not None
        assert ed1.json()["totals"]["confirmed"] == 1

        # Edit WITH confirm_again=True -> earlier confirmation invalidated.
        ed2 = await c.patch(f"{BASE}/announcements/{created['id']}", json={"title": "Rules v3", "confirm_again": True})
        assert ed2.status_code == 200
        assert ed2.json()["confirm_version"] == 3
        assert ed2.json()["totals"]["confirmed"] == 0

        set_actor(_actor(ENG_EMP))
        detail = await c.get(f"{BASE}/me/announcements/{created['id']}")
        assert detail.json()["needs_confirmation"] is True

        # Second org gets 404 everywhere.
        set_actor(_actor(
            OUTSIDER_ID, org_id=OTHER_ORG_ID, user_type="client_admin", is_superuser=True,
            perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE}),
        ))
        assert (await c.get(f"{BASE}/announcements/{created['id']}")).status_code == 404
        assert (await c.get(f"{BASE}/me/announcements/{created['id']}")).status_code == 404

        # End moves notice to past history.
        set_actor(_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
        assert (await c.post(f"{BASE}/announcements/{created['id']}/end")).status_code == 200
        assert (await c.patch(f"{BASE}/announcements/{created['id']}", json={"title": "X"})).status_code == 409

        set_actor(_actor(ENG_EMP))
        assert (await c.get(f"{BASE}/me/announcements?state=current")).json()["data"] == []
        assert [a["id"] for a in (await c.get(f"{BASE}/me/announcements?state=past")).json()["data"]] == [created["id"]]

        # Withdraw hides from readers completely (404).
        set_actor(_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
        w = (await c.post(f"{BASE}/announcements", json={
            "title": "Oops", "message": "Retracted", "audience_kind": "everyone"
        })).json()
        await c.post(f"{BASE}/announcements/{w['id']}/publish")
        await _drain_sends()
        assert (await c.post(f"{BASE}/announcements/{w['id']}/withdraw")).status_code == 200

        set_actor(_actor(ENG_EMP))
        assert (await c.get(f"{BASE}/me/announcements/{w['id']}")).status_code == 404

        events = [kw["event_type"] for _, kw in audit_calls]
        assert "communication.announcement.published" in events
        assert "communication.announcement.updated" in events
        assert "communication.announcement.ended" in events
        assert "communication.announcement.withdrawn" in events
    finally:
        audit_client.record = orig_record


async def test_channel_lock_refuses_non_in_app_and_clamps_stored_rows(env):
    c = env["client"]
    sf = env["session_factory"]

    from dependencies import get_actor
    app.dependency_overrides[get_actor] = lambda: _actor(
        ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.NOTIFICATION_MANAGE})
    )

    # Catalog advertises allowed_channels and locked_default.
    cat = await c.get(f"{BASE}/notification-catalog")
    assert cat.status_code == 200
    modules = {m["module"]: m for m in cat.json()["modules"]}
    assert "announcements" in modules
    assert modules["announcements"]["label"] == "Announcements"
    events = {e["code"]: e for e in modules["announcements"]["events"]}
    pub_ev = events["communication.announcement.published.v1"]
    assert pub_ev["allowed_channels"] == ["in_app"]
    assert pub_ev["locked_default"] is True

    # Settings update refuses email/sms/whatsapp/webhook/fallback with 422.
    for bad in (
        {"enabled": True, "staff_channels": ["in_app", "email"], "customer_channels": [], "recipients": ["affected_user"]},
        {"enabled": True, "staff_channels": ["in_app"], "customer_channels": [], "fallback_channel": "sms", "recipients": ["affected_user"]},
        {"enabled": True, "staff_channels": ["whatsapp"], "customer_channels": [], "recipients": ["affected_user"]},
    ):
        res = await c.put(f"{BASE}/notification-settings/communication.announcement.published.v1", json=bad)
        assert res.status_code == 422, res.text

    # Even if a stored row manually bypasses validation, effective_setting strips forbidden channels & fallback.
    async with sf() as session:
        session.add(NotificationRule(
            organization_id=TEST_ORG_ID,
            code="communication.announcement.published.v1",
            event_type="communication.announcement.published.v1",
            template_code="t",
            recipient_selector={},
            channel_types="in_app,email",
            staff_channels=["in_app", "email", "sms"],
            customer_channels=["whatsapp"],
            fallback_channel="webhook",
            recipients=["affected_user"],
            enabled=True,
            locked=True,
        ))
        await session.commit()
        eff = await notification_settings.effective_setting(
            session, TEST_ORG_ID, "communication.announcement.published.v1"
        )
        assert eff.staff_channels == ("in_app",)
        assert eff.customer_channels == ()
        assert eff.fallback_channel is None

    # Publishing produces ONLY in_app deliveries.
    created = (await c.post(f"{BASE}/announcements", json={
        "title": "Locked check", "message": "In-app only", "audience_kind": "everyone"
    })).json()
    await c.post(f"{BASE}/announcements/{created['id']}/publish")
    await _drain_sends()
    async with sf() as session:
        deliveries = (await session.execute(select(Delivery))).scalars().all()
        assert deliveries and all(d.channel_type == "in_app" for d in deliveries)


async def test_files_validation_access_and_withdrawn_hidden(env):
    c = env["client"]
    set_actor = env["set_actor"]

    created = (await c.post(f"{BASE}/announcements", json={
        "title": "With files", "message": "See attached", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).json()
    aid = created["id"]

    # Reject bogus content pretending to be PDF.
    bad = await c.post(f"{BASE}/announcements/{aid}/files", json={
        "file_name": "evil.pdf", "content_base64": base64.b64encode(b"not a pdf").decode()
    })
    assert bad.status_code == 422

    # Accept real PDF & PNG.
    pdf = await c.post(f"{BASE}/announcements/{aid}/files", json={
        "file_name": "policy.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
    })
    assert pdf.status_code == 201, pdf.text
    file_id = pdf.json()["id"]

    await c.post(f"{BASE}/announcements/{aid}/publish")
    await _drain_sends()

    # Reader inside audience opens file.
    set_actor(_actor(ENG_EMP, member_units=frozenset({UNIT_ENG})))
    link = await c.get(f"{BASE}/me/announcements/{aid}/files/{file_id}")
    assert link.status_code == 200
    assert link.json()["url"].startswith("https://")

    # Reader outside audience gets 404.
    set_actor(_actor(SALES_EMP, member_units=frozenset({UNIT_SALES})))
    assert (await c.get(f"{BASE}/me/announcements/{aid}/files/{file_id}")).status_code == 404

    # Withdraw hides file too (404).
    set_actor(_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
    await c.post(f"{BASE}/announcements/{aid}/withdraw")
    set_actor(_actor(ENG_EMP, member_units=frozenset({UNIT_ENG})))
    assert (await c.get(f"{BASE}/me/announcements/{aid}/files/{file_id}")).status_code == 404


async def test_local_timezone_schedule_and_utc_responses_and_manual_remind(env):
    c = env["client"]
    sf = env["session_factory"]

    # Schedule in Asia/Kolkata naive local time (tomorrow 15:30 IST == 10:00 UTC).
    ist = ZoneInfo("Asia/Kolkata")
    tomorrow_ist = (datetime.now(ist) + timedelta(days=1)).replace(hour=15, minute=30, second=0, microsecond=0)
    naive_ist = tomorrow_ist.replace(tzinfo=None).isoformat()
    expected_utc = tomorrow_ist.astimezone(timezone.utc)

    created = (await c.post(f"{BASE}/announcements", json={
        "title": "Scheduled IST", "message": "Hello", "label": "info", "audience_kind": "everyone",
        "publish_at": naive_ist,
    })).json()
    assert created["status"] == "scheduled"
    assert created["publish_at"].endswith(("Z", "+00:00"))
    parsed = datetime.fromisoformat(created["publish_at"])
    assert abs((parsed - expected_utc).total_seconds()) < 1

    # Past publish_at rejected.
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Past", "message": "No", "audience_kind": "everyone", "publish_at": past
    })).status_code == 422

    # Control chars rejected, message length enforced.
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Bad\x00Title", "message": "Hi", "audience_kind": "everyone"
    })).status_code == 422
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Long", "message": "x" * 5001, "audience_kind": "everyone"
    })).status_code == 422

    # Manual remind on info notice reminds unread only, then cooldown leaves them out for 1 hour.
    info = (await c.post(f"{BASE}/announcements", json={
        "title": "Reminder target", "message": "Check", "label": "info", "audience_kind": "everyone"
    })).json()
    info_pub = await c.post(f"{BASE}/announcements/{info['id']}/publish")
    assert info_pub.status_code == 200, info_pub.text
    assert info_pub.json()["status"] == "published"
    await _drain_sends()

    env["set_actor"](_actor(ENG_EMP))
    await c.post(f"{BASE}/me/announcements/{info['id']}/read")
    assert (await c.post(f"{BASE}/me/announcements/{info['id']}/confirm")).status_code == 422

    env["set_actor"](_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
    r1 = await c.post(f"{BASE}/announcements/{info['id']}/remind")
    assert r1.status_code == 200
    assert r1.json()["reminded"] == len(env["identity"].people_by_id) - 1
    r2 = await c.post(f"{BASE}/announcements/{info['id']}/remind")
    assert r2.json()["reminded"] == 0

    # No end date stays visible; reader ordering puts unconfirmed must_read & important first.
    imp = (await c.post(f"{BASE}/announcements", json={
        "title": "Important", "message": "Pin", "label": "important", "audience_kind": "everyone"
    })).json()
    imp_pub = await c.post(f"{BASE}/announcements/{imp['id']}/publish")
    assert imp_pub.status_code == 200, imp_pub.text
    assert imp_pub.json()["status"] == "published"
    must = (await c.post(f"{BASE}/announcements", json={
        "title": "Must read", "message": "Confirm", "label": "must_read", "audience_kind": "everyone"
    })).json()
    must_pub = await c.post(f"{BASE}/announcements/{must['id']}/publish")
    assert must_pub.status_code == 200, must_pub.text
    assert must_pub.json()["status"] == "published"
    await _drain_sends()

    env["set_actor"](_actor(SALES_EMP))
    ordered = (await c.get(f"{BASE}/me/announcements?state=current")).json()["data"]
    assert [a["title"] for a in ordered[:2]] == ["Must read", "Important"]

    # Confirming removes priority 0; audience preview returns both counts.
    env["set_actor"](_actor(ADMIN_ID, user_type="client_admin", is_superuser=True, perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE})))
    env["people"].count = 7
    preview = await c.post(f"{BASE}/announcements/audience-preview", json={"audience_kind": "everyone"})
    assert preview.status_code == 200
    assert preview.json() == {"recipient_count": len(env["identity"].people_by_id), "without_login_count": 7}

    async with sf() as session:
        assert (await session.execute(select(Notification))).scalars().first() is not None


async def test_identity_client_only_sends_with_units_when_requested():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={
            "user_id": str(ADMIN_ID),
            "organization_id": str(TEST_ORG_ID),
            "user_type": "employee",
            "name": "A",
            "is_superuser": False,
            "permissions": [],
            "own_records_only": [],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://identity") as http:
        client = IdentityClient(http, "tok")
        await client.resolve_actor("Bearer x", None)
        await client.resolve_actor("Bearer x", None, with_units=True)

    assert "with_units" not in seen[0]
    assert seen[1].get("with_units") == "true"


async def test_lost_update_guards_patch_upload_and_delete(env):
    c = env["client"]
    sf = env["session_factory"]
    identity = env["identity"]
    documents = env["documents"]

    # 1. PATCH draft while worker publishes it during network call -> 409, status stays published.
    draft_res = await c.post(f"{BASE}/announcements", json={
        "title": "Draft race", "message": "Initial", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })
    assert draft_res.status_code == 201
    draft_id = uuid.UUID(draft_res.json()["id"])

    orig_tz = identity.organization_timezones

    async def publish_during_tz():
        async with sf() as s:
            ann = await s.get(Announcement, draft_id)
            ann.status = "published"
            ann.published_at = datetime.now(timezone.utc)
            await s.commit()
        return await orig_tz()

    identity.organization_timezones = publish_during_tz
    try:
        future_ist = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(tzinfo=None).isoformat()
        patch_res = await c.patch(f"{BASE}/announcements/{draft_id}", json={
            "title": "Overwritten",
            "audience_kind": "everyone",
            "publish_at": future_ist,
        })
        assert patch_res.status_code == 409
    finally:
        identity.organization_timezones = orig_tz

    async with sf() as s:
        reloaded = await s.get(Announcement, draft_id)
        assert reloaded.status == "published"
        assert reloaded.title == "Draft race"
        assert reloaded.audience_kind == "units"

    # 2. upload_file when notice is withdrawn during documents.store_file -> 409, no file saved.
    from models.announcement import AnnouncementFile
    orig_store = documents.store_file

    async def withdraw_during_store(*args, **kwargs):
        async with sf() as s:
            ann = await s.get(Announcement, draft_id)
            ann.status = "withdrawn"
            await s.commit()
        return await orig_store(*args, **kwargs)

    documents.store_file = withdraw_during_store
    try:
        up = await c.post(f"{BASE}/announcements/{draft_id}/files", json={
            "file_name": "late.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
        })
        assert up.status_code == 409
    finally:
        documents.store_file = orig_store

    async with sf() as s:
        files = (await s.execute(select(AnnouncementFile).where(AnnouncementFile.announcement_id == draft_id))).scalars().all()
        assert files == []

    # 3. upload_file when 10th file lands during documents.store_file -> 409, stays at 10 files.
    other = (await c.post(f"{BASE}/announcements", json={
        "title": "Ten files", "message": "Max", "audience_kind": "everyone"
    })).json()
    other_id = uuid.UUID(other["id"])
    for idx in range(9):
        res = await c.post(f"{BASE}/announcements/{other_id}/files", json={
            "file_name": f"f{idx}.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
        })
        assert res.status_code == 201

    async def fill_tenth_during_store(*args, **kwargs):
        async with sf() as s:
            s.add(AnnouncementFile(
                announcement_id=other_id,
                document_id=uuid.uuid4(),
                name="tenth.pdf",
                mime_type="application/pdf",
                size_bytes=len(PDF_BYTES),
                sha256="a" * 64,
                uploaded_by=ADMIN_ID,
            ))
            await s.commit()
        return await orig_store(*args, **kwargs)

    documents.store_file = fill_tenth_during_store
    try:
        up11 = await c.post(f"{BASE}/announcements/{other_id}/files", json={
            "file_name": "eleventh.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
        })
        assert up11.status_code == 409
    finally:
        documents.store_file = orig_store

    async with sf() as s:
        active = (await s.execute(
            select(AnnouncementFile).where(AnnouncementFile.announcement_id == other_id, AnnouncementFile.removed_at.is_(None))
        )).scalars().all()
        assert len(active) == 10

    # 4. delete_file on ended notice -> 409; already-removed file -> 404.
    pub = await c.post(f"{BASE}/announcements/{other_id}/publish")
    assert pub.status_code == 200
    await _drain_sends()
    file_id = active[0].id
    assert (await c.delete(f"{BASE}/announcements/{other_id}/files/{file_id}")).status_code == 204
    assert (await c.delete(f"{BASE}/announcements/{other_id}/files/{file_id}")).status_code == 404
    assert (await c.post(f"{BASE}/announcements/{other_id}/end")).status_code == 200
    assert (await c.delete(f"{BASE}/announcements/{other_id}/files/{active[1].id}")).status_code == 409


async def test_publish_route_returns_409_when_audience_changes_during_network_call(env):
    c = env["client"]
    sf = env["session_factory"]
    identity = env["identity"]

    # Immediate publish: audience changed during resolve_audience -> 409, stays draft, 0 recipients.
    d1 = (await c.post(f"{BASE}/announcements", json={
        "title": "Stale pub", "message": "Body", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).json()
    d1_id = uuid.UUID(d1["id"])
    orig_staff = identity.staff_people

    async def mutate_audience_during_staff(org_id, unit_ids=None):
        async with sf() as s:
            ann = await s.get(Announcement, d1_id)
            ann.audience_kind = "units"
            ann.audience_unit_ids = [str(UNIT_SALES)]
            await s.commit()
        return await orig_staff(org_id, unit_ids)

    identity.staff_people = mutate_audience_during_staff
    try:
        res = await c.post(f"{BASE}/announcements/{d1_id}/publish")
        assert res.status_code == 409
    finally:
        identity.staff_people = orig_staff

    async with sf() as s:
        assert (await s.get(Announcement, d1_id)).status == "draft"
        recs = (await s.execute(select(AnnouncementRecipient).where(AnnouncementRecipient.announcement_id == d1_id))).scalars().all()
        assert recs == []

    # Scheduled publish: audience changed during organization_zone -> 409, stays draft.
    d2 = (await c.post(f"{BASE}/announcements", json={
        "title": "Stale sched", "message": "Body", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).json()
    d2_id = uuid.UUID(d2["id"])
    orig_tz = identity.organization_timezones

    async def mutate_audience_during_tz():
        async with sf() as s:
            ann = await s.get(Announcement, d2_id)
            ann.audience_kind = "everyone"
            ann.audience_unit_ids = []
            await s.commit()
        return await orig_tz()

    identity.organization_timezones = mutate_audience_during_tz
    try:
        future_ist = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(tzinfo=None).isoformat()
        res = await c.post(f"{BASE}/announcements/{d2_id}/publish", json={"publish_at": future_ist})
        assert res.status_code == 409
    finally:
        identity.organization_timezones = orig_tz

    async with sf() as s:
        assert (await s.get(Announcement, d2_id)).status == "draft"


async def test_unit_limited_manage_gives_no_manager_privileges(env):
    c = env["client"]
    set_actor = env["set_actor"]

    # AUTHOR_A creates a notice for ENG.
    set_actor(_actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_ENG})},
    ))
    created = (await c.post(f"{BASE}/announcements", json={
        "title": "A notice", "message": "Hello", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).json()
    aid = created["id"]
    up = await c.post(f"{BASE}/announcements/{aid}/files", json={
        "file_name": "a.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
    })
    assert up.status_code == 201
    fid = up.json()["id"]

    # Unit-limited manage alone (even covering UNIT_ENG) sees and changes nothing of AUTHOR_A.
    set_actor(_actor(
        MANAGER_ID,
        perms=frozenset({permissions.ANNOUNCEMENT_MANAGE}),
        unit_scopes={permissions.ANNOUNCEMENT_MANAGE: frozenset({UNIT_ENG})},
    ))
    listed = await c.get(f"{BASE}/announcements")
    assert listed.status_code == 200
    assert listed.json()["data"] == []
    assert (await c.get(f"{BASE}/announcements/{aid}")).status_code == 404
    assert (await c.patch(f"{BASE}/announcements/{aid}", json={"title": "Nope"})).status_code == 404
    assert (await c.post(f"{BASE}/announcements/{aid}/publish")).status_code == 404
    assert (await c.post(f"{BASE}/announcements/{aid}/withdraw")).status_code == 404
    assert (await c.get(f"{BASE}/announcements/{aid}/readers")).status_code == 404
    assert (await c.get(f"{BASE}/announcements/{aid}/files/{fid}")).status_code == 404

    # Unit-limited manage + unit-limited post still follows `post` reach on own notices and gets 404 on others.
    set_actor(_actor(
        MANAGER_ID,
        perms=frozenset({permissions.ANNOUNCEMENT_MANAGE, permissions.ANNOUNCEMENT_POST}),
        unit_scopes={
            permissions.ANNOUNCEMENT_MANAGE: frozenset({UNIT_ENG}),
            permissions.ANNOUNCEMENT_POST: frozenset({UNIT_BE}),
        },
    ))
    assert (await c.get(f"{BASE}/announcements/{aid}")).status_code == 404
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Blocked", "message": "No", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).status_code == 403
    assert (await c.post(f"{BASE}/announcements", json={
        "title": "Allowed", "message": "Yes", "audience_kind": "units", "audience_unit_ids": [str(UNIT_BE)]
    })).status_code == 201


async def test_non_manager_patch_rechecks_reach_even_for_text_or_schedule_only(env):
    c = env["client"]
    set_actor = env["set_actor"]

    set_actor(_actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_ENG})},
    ))
    created = (await c.post(f"{BASE}/announcements", json={
        "title": "Eng draft", "message": "Text", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
    })).json()
    aid = created["id"]

    # Shrink poster's reach to UNIT_BE only.
    set_actor(_actor(
        AUTHOR_A,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_BE})},
    ))
    future_ist = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(tzinfo=None).isoformat()
    assert (await c.patch(f"{BASE}/announcements/{aid}", json={"title": "Renamed"})).status_code == 403
    assert (await c.patch(f"{BASE}/announcements/{aid}", json={"message": "Changed"})).status_code == 403
    assert (await c.patch(f"{BASE}/announcements/{aid}", json={"publish_at": future_ist})).status_code == 403


async def test_withdraw_deletes_notifications_and_body_excludes_message_text(env):
    c = env["client"]
    sf = env["session_factory"]
    secret_text = "CONFIDENTIAL_BODY_TOKEN_98765"

    # Publish one notice that stays and one that will be withdrawn.
    kept = (await c.post(f"{BASE}/announcements", json={
        "title": "Kept notice", "message": "Normal text", "label": "info", "audience_kind": "everyone"
    })).json()
    assert (await c.post(f"{BASE}/announcements/{kept['id']}/publish")).status_code == 200
    target = (await c.post(f"{BASE}/announcements", json={
        "title": "Sensitive title", "message": secret_text, "label": "must_read", "audience_kind": "everyone"
    })).json()
    assert (await c.post(f"{BASE}/announcements/{target['id']}/publish")).status_code == 200
    await _drain_sends()

    # Manual reminder also must not leak message text into notification body/data.
    remind_res = await c.post(f"{BASE}/announcements/{target['id']}/remind")
    assert remind_res.status_code == 200
    assert remind_res.json()["reminded"] > 0

    kept_id = uuid.UUID(kept["id"])
    target_id = uuid.UUID(target["id"])
    async with sf() as s:
        notifs = (await s.execute(select(Notification).where(Notification.subject_id == target_id))).scalars().all()
        assert len(notifs) == 2
        for n in notifs:
            assert n.title == "Sensitive title"
            assert secret_text not in (n.body or "")
            assert secret_text not in str(n.data or {})
        inbox_before = (await s.execute(
            select(InboxItem).join(Notification, InboxItem.notification_id == Notification.id)
            .where(Notification.subject_id == target_id)
        )).scalars().all()
        assert inbox_before

        # Add a delivery attempt row so we verify full cleanup chain.
        from models.notification import DeliveryAttempt
        deliv = (await s.execute(select(Delivery).where(Delivery.notification_id == notifs[0].id))).scalars().first()
        deliv_id = deliv.id
        s.add(DeliveryAttempt(delivery_id=deliv_id, attempt_no=1, success=True))
        await s.commit()

    # Withdraw cleans up target's notifications, inbox items, deliveries, and attempts; leaves kept alone.
    w_res = await c.post(f"{BASE}/announcements/{target_id}/withdraw")
    assert w_res.status_code == 200
    async with sf() as s:
        assert (await s.execute(select(Notification).where(Notification.subject_id == target_id))).scalars().all() == []
        assert (await s.execute(select(InboxItem).where(InboxItem.action_url == f"/announcements/{target_id}"))).scalars().all() == []
        assert (await s.execute(select(Delivery).where(Delivery.id == deliv_id))).scalars().all() == []
        assert (await s.execute(select(DeliveryAttempt).where(DeliveryAttempt.delivery_id == deliv_id))).scalars().all() == []
        assert (await s.execute(select(Notification).where(Notification.subject_id == kept_id))).scalars().all()

    # Remind on withdrawn notice returns 409.
    assert (await c.post(f"{BASE}/announcements/{target_id}/remind")).status_code == 409


async def test_reader_lists_page_past_in_sql_and_filter_people_current(env):
    c = env["client"]
    set_actor = env["set_actor"]

    # Create 3 ended notices where ENG_EMP is a recipient, plus 1 ended notice where ENG_EMP is NOT.
    eng_ended_ids = []
    for i in range(3):
        a = (await c.post(f"{BASE}/announcements", json={
            "title": f"Past {i}", "message": "Done", "audience_kind": "units", "audience_unit_ids": [str(UNIT_ENG)]
        })).json()
        assert (await c.post(f"{BASE}/announcements/{a['id']}/publish")).status_code == 200
        assert (await c.post(f"{BASE}/announcements/{a['id']}/end")).status_code == 200
        eng_ended_ids.append(a["id"])

    sales_ended = (await c.post(f"{BASE}/announcements", json={
        "title": "Sales past", "message": "Not for eng", "audience_kind": "units", "audience_unit_ids": [str(UNIT_SALES)]
    })).json()
    assert (await c.post(f"{BASE}/announcements/{sales_ended['id']}/publish")).status_code == 200
    assert (await c.post(f"{BASE}/announcements/{sales_ended['id']}/end")).status_code == 200

    # Create 2 published people-audience notices: one for ENG_EMP, one only for SALES_EMP.
    for_eng = (await c.post(f"{BASE}/announcements", json={
        "title": "For Eng only", "message": "DM", "audience_kind": "people", "audience_user_ids": [str(ENG_EMP)]
    })).json()
    assert (await c.post(f"{BASE}/announcements/{for_eng['id']}/publish")).status_code == 200
    for_sales = (await c.post(f"{BASE}/announcements", json={
        "title": "For Sales only", "message": "DM", "audience_kind": "people", "audience_user_ids": [str(SALES_EMP)]
    })).json()
    assert (await c.post(f"{BASE}/announcements/{for_sales['id']}/publish")).status_code == 200
    await _drain_sends()

    set_actor(_actor(ENG_EMP, member_units=frozenset({UNIT_ENG})))

    # Past paginates cleanly with limit=2 and excludes sales_ended.
    p1 = (await c.get(f"{BASE}/me/announcements?state=past&limit=2")).json()
    assert len(p1["data"]) == 2
    assert p1["page"]["has_more"] is True
    p2 = (await c.get(f"{BASE}/me/announcements?state=past&limit=2&cursor={p1['page']['next_cursor']}")).json()
    assert len(p2["data"]) == 1
    assert p2["page"]["has_more"] is False
    seen_past = {row["id"] for row in p1["data"] + p2["data"]}
    assert seen_past == set(eng_ended_ids)
    assert sales_ended["id"] not in seen_past

    # Current includes for_eng and excludes for_sales.
    cur = (await c.get(f"{BASE}/me/announcements?state=current")).json()["data"]
    cur_ids = {row["id"] for row in cur}
    assert for_eng["id"] in cur_ids
    assert for_sales["id"] not in cur_ids


async def test_author_file_link_allows_author_and_manager_outside_audience(env):
    c = env["client"]
    set_actor = env["set_actor"]

    # ADMIN creates a SALES-only notice and attaches a PDF (AUTHOR_A/MANAGER_ID are not in SALES).
    created = (await c.post(f"{BASE}/announcements", json={
        "title": "Sales doc", "message": "Check", "audience_kind": "units", "audience_unit_ids": [str(UNIT_SALES)]
    })).json()
    aid = created["id"]
    up = await c.post(f"{BASE}/announcements/{aid}/files", json={
        "file_name": "sales.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
    })
    assert up.status_code == 201
    fid = up.json()["id"]
    assert (await c.post(f"{BASE}/announcements/{aid}/publish")).status_code == 200
    await _drain_sends()

    # Company-wide manager outside SALES cannot open via reader endpoint, CAN open via author endpoint.
    set_actor(_actor(MANAGER_ID, perms=frozenset({permissions.ANNOUNCEMENT_MANAGE}), member_units=frozenset({UNIT_ENG})))
    assert (await c.get(f"{BASE}/me/announcements/{aid}/files/{fid}")).status_code == 404
    link = await c.get(f"{BASE}/announcements/{aid}/files/{fid}")
    assert link.status_code == 200
    assert link.json()["file_name"] == "sales.pdf"
    assert link.json()["url"].startswith("https://")

    # Author outside audience also opens via author endpoint (even on own ENG notice when not in ENG).
    set_actor(_actor(
        AUTHOR_B,
        perms=frozenset({permissions.ANNOUNCEMENT_POST}),
        unit_scopes={permissions.ANNOUNCEMENT_POST: frozenset({UNIT_SALES})},
        member_units=frozenset({UNIT_ENG}),
    ))
    own = (await c.post(f"{BASE}/announcements", json={
        "title": "B sales", "message": "Msg", "audience_kind": "units", "audience_unit_ids": [str(UNIT_SALES)]
    })).json()
    own_up = await c.post(f"{BASE}/announcements/{own['id']}/files", json={
        "file_name": "b.pdf", "content_base64": base64.b64encode(PDF_BYTES).decode()
    })
    own_fid = own_up.json()["id"]
    assert (await c.get(f"{BASE}/announcements/{own['id']}/files/{own_fid}")).status_code == 200

    # AUTHOR_A (not author, not manager) gets 404 on both notices.
    set_actor(_actor(AUTHOR_A, perms=frozenset({permissions.ANNOUNCEMENT_POST})))
    assert (await c.get(f"{BASE}/announcements/{aid}/files/{fid}")).status_code == 404
    assert (await c.get(f"{BASE}/announcements/{own['id']}/files/{own_fid}")).status_code == 404

    # Other org gets 404.
    set_actor(_actor(
        OUTSIDER_ID, org_id=OTHER_ORG_ID, user_type="client_admin", is_superuser=True,
        perms=frozenset({permissions.ANNOUNCEMENT_POST, permissions.ANNOUNCEMENT_MANAGE}),
    ))
    assert (await c.get(f"{BASE}/announcements/{aid}/files/{fid}")).status_code == 404

    # Deleted file returns 404.
    set_actor(_actor(MANAGER_ID, perms=frozenset({permissions.ANNOUNCEMENT_MANAGE})))
    assert (await c.delete(f"{BASE}/announcements/{aid}/files/{fid}")).status_code == 204
    assert (await c.get(f"{BASE}/announcements/{aid}/files/{fid}")).status_code == 404


async def test_audit_confirm_version_records_real_old_value(env):
    c = env["client"]
    audit_calls = []
    orig_record = audit_client.record
    audit_client.record = lambda org, **kw: audit_calls.append((org, kw))
    try:
        created = (await c.post(f"{BASE}/announcements", json={
            "title": "Audit test", "message": "v1", "label": "must_read", "audience_kind": "everyone"
        })).json()
        assert (await c.post(f"{BASE}/announcements/{created['id']}/publish")).status_code == 200
        await _drain_sends()

        # First edit without confirm_again: version=2, confirm_version stays 1.
        ed1 = await c.patch(f"{BASE}/announcements/{created['id']}", json={"title": "Audit test v2"})
        assert ed1.status_code == 200
        assert ed1.json()["version"] == 2 and ed1.json()["confirm_version"] == 1

        # Second edit with confirm_again=True: version=3, confirm_version goes 1 -> 3.
        ed2 = await c.patch(f"{BASE}/announcements/{created['id']}", json={"title": "Audit test v3", "confirm_again": True})
        assert ed2.status_code == 200
        assert ed2.json()["version"] == 3 and ed2.json()["confirm_version"] == 3

        updated_events = [kw for _, kw in audit_calls if kw["event_type"] == "communication.announcement.updated"]
        confirm_changes = [ch for ch in updated_events[-1]["changes"] if ch[0] == "confirm_version"]
        assert confirm_changes == [("confirm_version", 1, 3)]
    finally:
        audit_client.record = orig_record
