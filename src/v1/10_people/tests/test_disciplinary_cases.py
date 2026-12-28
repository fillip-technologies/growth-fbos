"""
Disciplinary cases & warning letters tests (W1, W2): full lifecycle, reporter separation (even
superuser), Asia/Kolkata midnight due-date boundary, own-case invisibility, unit scopes where
letter and discipline reach differ, second organization isolation, employee secrecy before
delivery, failure rollback, double-issue idempotency, replacement preserving dates, withdraw
cancelling drafts, late replies, reply after decision refused, month-end active_until, settings
limits, notices contents, HTML escaping, `{{` rejection, filed warnings, template access, and
access logging committed per request.
"""

import base64
from datetime import date, datetime, timedelta, timezone
from typing import Optional
import uuid
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db
from dependencies import get_actor, get_documents_client, get_identity_client, get_revenue_client
from exceptions import DocumentsUnavailableError, LetterheadUnavailableError
from main import app
from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter
from models.worker import SensitiveAccessLog, Worker, WorkerTimelineEvent
import permissions
from services import disciplinary_cases as cases_service, local_time, notification_client
from services import letters as letters_service
from services.discipline_rules import add_calendar_months
from services.documents_client import FileLink
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from services.letter_pdf import LetterPage, letter_html
from tests.conftest import TEST_ORG_ID, TEST_USER_ID, FakeIdentity

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000888888")
IST = ZoneInfo("Asia/Kolkata")
PDF_SAMPLE = b"%PDF-1.4\n%sample\n"

REPORTER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000100001")
DECIDER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000100002")
EMP_USER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000100003")
HR_LETTER_ONLY_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000100004")
UNIT_A = uuid.UUID("0191f3a2-0011-7011-8077-000000200001")
UNIT_B = uuid.UUID("0191f3a2-0011-7011-8077-000000200002")

HR_ALL_PERMS = frozenset([
    permissions.EMPLOYEE_READ,
    permissions.LETTER_READ,
    permissions.LETTER_MANAGE,
    permissions.DISCIPLINE_READ,
    permissions.DISCIPLINE_MANAGE,
])


class FakeDocuments:
    def __init__(self) -> None:
        self.down = False
        self.stored: dict[uuid.UUID, dict] = {}
        self.opened: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = []

    async def store_letter_file(
        self,
        organization_id: uuid.UUID,
        letter_id: uuid.UUID,
        *,
        file_name: str,
        mime_type: str,
        content: bytes,
        title: str,
    ) -> uuid.UUID:
        if self.down:
            raise DocumentsUnavailableError()
        doc_id = uuid.uuid4()
        self.stored[doc_id] = {
            "organization_id": organization_id,
            "letter_id": letter_id,
            "file_name": file_name,
            "mime_type": mime_type,
            "content": content,
            "title": title,
        }
        return doc_id

    async def letter_file_link(
        self,
        organization_id: uuid.UUID,
        letter_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        if self.down:
            raise DocumentsUnavailableError()
        item = self.stored.get(document_id)
        if item is None or item["organization_id"] != organization_id or item["letter_id"] != letter_id:
            return None
        self.opened.append((organization_id, letter_id, for_user_id))
        return FileLink(
            url=f"https://docs.example.test/{document_id}",
            expires_at="2026-12-24T12:01:00Z",
            file_name=item["file_name"],
        )


class FakeRevenue:
    def __init__(self) -> None:
        self.down = False
        self.images: Optional[dict] = None

    async def letterhead_images(self, organization_id: uuid.UUID) -> Optional[dict]:
        if self.down:
            raise LetterheadUnavailableError()
        return self.images


class FrozenDatetime(datetime):
    _now_utc: datetime = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return cls._now_utc.astimezone(tz)
        return cls._now_utc.replace(tzinfo=None)


@pytest.fixture
def fakes(identity):
    docs = FakeDocuments()
    rev = FakeRevenue()
    notices: list[dict] = []
    org_names: dict[uuid.UUID, Optional[str]] = {TEST_ORG_ID: "Acme Pvt Ltd", OTHER_ORG_ID: "Other Corp"}

    async def fake_org_name(org_id: uuid.UUID) -> Optional[str]:
        return org_names.get(org_id)

    identity.organization_name = fake_org_name
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    identity.timezones[OTHER_ORG_ID] = "Asia/Kolkata"
    local_time.clear_cache()

    orig_notify = notification_client.notification_client.notify

    def capture_notify(org_id, recipients, **kwargs):
        notices.append({"organization_id": org_id, "recipients": recipients, **kwargs})

    notification_client.notification_client.notify = capture_notify
    app.dependency_overrides[get_documents_client] = lambda: docs
    app.dependency_overrides[get_revenue_client] = lambda: rev
    yield {"docs": docs, "rev": rev, "notices": notices, "identity": identity}
    notification_client.notification_client.notify = orig_notify
    app.dependency_overrides.pop(get_documents_client, None)
    app.dependency_overrides.pop(get_revenue_client, None)
    local_time.clear_cache()


def as_actor(
    user_id: uuid.UUID,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    perms: frozenset[str] = HR_ALL_PERMS,
    is_superuser: bool = False,
    unit_scopes: Optional[dict[str, frozenset[uuid.UUID]]] = None,
) -> None:
    actor = Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type="employee",
        name="User",
        is_superuser=is_superuser,
        permissions=perms,
        unit_scopes=unit_scopes or {},
    )
    app.dependency_overrides[get_actor] = lambda: actor


async def make_worker(
    db_session: AsyncSession,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_id: Optional[uuid.UUID] = EMP_USER_ID,
    unit_id: Optional[uuid.UUID] = UNIT_A,
    first_name: str = "Asha",
    last_name: str = "Verma",
    code: Optional[str] = None,
) -> Worker:
    worker = Worker(
        organization_id=org_id,
        user_id=user_id,
        unit_id=unit_id,
        worker_code=code or f"EMP-{uuid.uuid4().hex[:6].upper()}",
        first_name=first_name,
        last_name=last_name,
        work_email=f"{uuid.uuid4().hex[:8]}@company.com",
        designation="Software Engineer",
        date_of_joining=date(2024, 1, 1),
    )
    db_session.add(worker)
    await db_session.flush()
    return worker


def _ist_today() -> date:
    return datetime.now(IST).date()


async def _create_case(client, worker_id: uuid.UUID, **overrides) -> dict:
    payload = {
        "worker_id": str(worker_id),
        "category": "attendance",
        "incident_date": (_ist_today() - timedelta(days=2)).isoformat(),
        "description": "Late arrival on three consecutive days without notice.",
        "internal_note": "Supervisor raised privately.",
        **overrides,
    }
    res = await client.post(f"{BASE}/disciplinary-cases", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


async def _letter_id_of(case_json: dict, letter_type: str) -> str:
    matches = [l for l in case_json["letters"] if l["letter_type"] == letter_type and l["status"] != "cancelled"]
    assert matches, f"No active {letter_type} letter in {case_json['letters']}"
    return matches[-1]["id"]


async def _open_to_awaiting_reply(client, worker_id: uuid.UUID, due_days: int = 5) -> tuple[dict, str]:
    created = await _create_case(client, worker_id)
    due = (_ist_today() + timedelta(days=due_days)).isoformat()
    asked = await client.post(
        f"{BASE}/disciplinary-cases/{created['id']}/ask-explanation",
        json={"reply_due_date": due},
    )
    assert asked.status_code == 200, asked.text
    notice_id = await _letter_id_of(asked.json(), "explanation_notice")
    issued = await client.post(f"{BASE}/letters/{notice_id}/issue")
    assert issued.status_code == 200, issued.text
    detail = await client.get(f"{BASE}/disciplinary-cases/{created['id']}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "awaiting_reply"
    return detail.json(), notice_id


async def test_month_end_active_until():
    assert add_calendar_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_calendar_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_calendar_months(date(2024, 2, 29), 12) == date(2025, 2, 28)
    assert add_calendar_months(date(2026, 3, 31), 3) == date(2026, 6, 30)
    assert add_calendar_months(date(2026, 8, 31), 6) == date(2027, 2, 28)
    assert add_calendar_months(date(2026, 5, 15), 12) == date(2027, 5, 15)


async def test_full_lifecycle_and_employee_secrecy_until_warning_issued(async_client, db_session, fakes):
    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)

    # Reject {{ in description and future incident date.
    bad_braces = await async_client.post(
        f"{BASE}/disciplinary-cases",
        json={
            "worker_id": str(worker.id),
            "category": "attendance",
            "incident_date": _ist_today().isoformat(),
            "description": "Saw {{employee_name}} late",
        },
    )
    assert bad_braces.status_code == 422
    future = await async_client.post(
        f"{BASE}/disciplinary-cases",
        json={
            "worker_id": str(worker.id),
            "category": "attendance",
            "incident_date": (_ist_today() + timedelta(days=1)).isoformat(),
            "description": "Future incident",
        },
    )
    assert future.status_code == 422

    # Create case -> code assigned, reported_by is caller, edit allowed while no notice exists.
    case = await _create_case(async_client, worker.id)
    assert case["code"].startswith(f"CASE-{_ist_today().year}-")
    assert case["reported_by"] == str(REPORTER_ID)
    assert case["status"] == "reported"
    assert case["actions"]["edit"] is True
    assert case["actions"]["decide"] is False
    assert case["actions"]["decide_blocked_reason"]
    assert case["created_at"].endswith(("Z", "+00:00"))

    edited = await async_client.patch(
        f"{BASE}/disciplinary-cases/{case['id']}",
        json={"description": "Updated <script>alert(1)</script> late arrival details."},
    )
    assert edited.status_code == 200
    assert "Updated" in edited.json()["description"]

    # List rows omit free-text fields.
    listed = (await async_client.get(f"{BASE}/disciplinary-cases")).json()["data"]
    assert len(listed) == 1
    for forbidden in ("description", "internal_note", "reply_text", "decision_reason", "withdraw_reason"):
        assert forbidden not in listed[0]

    # Employee cannot see reported case before notice is issued.
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/me/disciplinary-cases")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/workers/me/disciplinary-cases/{case['id']}")).status_code == 404

    # Reporter asks for explanation twice while unissued -> updates due date and rewrites draft.
    as_actor(REPORTER_ID)
    bad_due = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation",
        json={"reply_due_date": _ist_today().isoformat()},
    )
    assert bad_due.status_code == 422

    due1 = (_ist_today() + timedelta(days=3)).isoformat()
    due2 = (_ist_today() + timedelta(days=7)).isoformat()
    asked1 = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation", json={"reply_due_date": due1}
    )
    assert asked1.status_code == 200
    notice_id = await _letter_id_of(asked1.json(), "explanation_notice")
    assert asked1.json()["actions"]["edit"] is True

    # Correcting the case while the request is still a draft corrects the draft too.
    before_fix = (await async_client.get(f"{BASE}/letters/{notice_id}")).json()["body"]
    original = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()["description"]
    fixed = await async_client.patch(
        f"{BASE}/disciplinary-cases/{case['id']}", json={"description": "Corrected incident text"}
    )
    assert fixed.status_code == 200, fixed.text
    assert "Corrected incident text" in (await async_client.get(f"{BASE}/letters/{notice_id}")).json()["body"]
    await async_client.patch(f"{BASE}/disciplinary-cases/{case['id']}", json={"description": original})
    assert (await async_client.get(f"{BASE}/letters/{notice_id}")).json()["body"] == before_fix

    # Cannot cancel a case's own draft via letters API.
    cancel_own = await async_client.post(f"{BASE}/letters/{notice_id}/cancel")
    assert cancel_own.status_code == 409
    assert cancel_own.json()["code"] == "LETTER_BELONGS_TO_CASE"

    # Repeat ask-explanation rewrites the same draft with the new due date.
    asked2 = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation", json={"reply_due_date": due2}
    )
    assert asked2.status_code == 200
    assert asked2.json()["reply_due_date"] == due2
    assert await _letter_id_of(asked2.json(), "explanation_notice") == notice_id
    notice_draft = (await async_client.get(f"{BASE}/letters/{notice_id}")).json()
    assert "<script>alert(1)</script>" in notice_draft["body"]

    # HTML is escaped in PDF rendering.
    html = letter_html(
        LetterPage(
            company_name="Acme",
            to_lines=("Asha",),
            subject=notice_draft["subject"],
            body=notice_draft["body"],
            dated=_ist_today(),
            number="SCN/2026/0001",
        )
    )
    assert "<script>" not in html and "&lt;script&gt;" in html

    # Issuing the notice moves case to awaiting_reply (reporter MAY handle the notice).
    issued_notice = await async_client.post(f"{BASE}/letters/{notice_id}/issue")
    assert issued_notice.status_code == 200, issued_notice.text
    assert issued_notice.json()["number"].startswith("SCN/")
    assert any(n["event_type"] == "people.letter.issued.v1" for n in fakes["notices"])

    # Employee sees the case as awaiting_reply with NO HR metadata.
    as_actor(EMP_USER_ID, perms=frozenset())
    my_list = (await async_client.get(f"{BASE}/workers/me/disciplinary-cases")).json()["data"]
    assert len(my_list) == 1 and my_list[0]["status"] == "awaiting_reply"
    my_case = (await async_client.get(f"{BASE}/workers/me/disciplinary-cases/{case['id']}")).json()
    assert my_case["status"] == "awaiting_reply"
    for secret in ("reported_by", "internal_note", "decided_by", "withdraw_reason", "earlier_active_warnings"):
        assert secret not in my_case

    # Employee replies -> moves to replied and notifies notice issuer neutrally.
    fakes["notices"].clear()
    replied = await async_client.post(
        f"{BASE}/workers/me/disciplinary-cases/{case['id']}/reply",
        json={"text": "My train was cancelled on those mornings."},
    )
    assert replied.status_code == 200, replied.text
    assert replied.json()["status"] == "under_review"
    assert replied.json()["reply_text"] == "My train was cancelled on those mornings."
    assert len(fakes["notices"]) == 1
    reply_notice = fakes["notices"][0]
    assert reply_notice["event_type"] == "people.discipline.reply_received.v1"
    assert reply_notice["roles"] == {"affected_user": [REPORTER_ID]}
    assert reply_notice["title"] == "A reply has arrived"
    assert reply_notice["action_url"] == f"/people/warnings/{case['id']}"
    combined = f"{reply_notice['title']} {reply_notice['body']} {reply_notice['data']}".lower()
    assert "asha" not in combined
    assert "attendance" not in combined
    assert "train" not in combined

    # Reporter cannot reply twice.
    assert (
        await async_client.post(f"{BASE}/workers/me/disciplinary-cases/{case['id']}/reply", json={"text": "Again"})
    ).status_code == 409

    # Reporter cannot decide even as superuser!
    as_actor(REPORTER_ID, is_superuser=True)
    reporter_detail = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert reporter_detail["actions"]["decide"] is False
    assert "reported" in reporter_detail["actions"]["decide_blocked_reason"].lower()
    bad_decide = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/decide",
        json={"decision": "written_warning", "reason": "Repeated late arrivals"},
    )
    assert bad_decide.status_code == 403

    # Decider decides -> refuses {{ in reason.
    as_actor(DECIDER_ID)
    assert (
        await async_client.post(
            f"{BASE}/disciplinary-cases/{case['id']}/decide",
            json={"decision": "written_warning", "reason": "Bad {{field}}"},
        )
    ).status_code == 422

    # Decider issues decision -> draft warning created, NOT active yet, INVISIBLE to employee!
    fakes["notices"].clear()
    decided = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/decide",
        json={"decision": "written_warning", "reason": "Unexcused late arrivals on three days."},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "decided"
    assert decided.json()["warning_issued_at"] is None
    assert decided.json()["is_active"] is False
    assert decided.json()["active_months"] == 12
    assert fakes["notices"] == []
    warning_id = await _letter_id_of(decided.json(), "warning")

    # Employee cannot learn of the undelivered decision by case, letters, or notices!
    as_actor(EMP_USER_ID, perms=frozenset())
    my_after_decide = (await async_client.get(f"{BASE}/workers/me/disciplinary-cases/{case['id']}")).json()
    assert my_after_decide["status"] == "under_review"
    assert my_after_decide["decision"] is None
    assert my_after_decide["decision_reason"] is None
    assert my_after_decide["warning_issued_at"] is None
    assert my_after_decide["active_until"] is None
    assert my_after_decide["is_active"] is False
    my_letters = (await async_client.get(f"{BASE}/workers/me/letters")).json()["data"]
    assert all(l["letter_type"] != "warning" for l in my_letters)
    assert (await async_client.get(f"{BASE}/workers/me/letters/{warning_id}")).status_code == 404

    # Reporter cannot edit or issue the warning letter even as superuser!
    as_actor(REPORTER_ID, is_superuser=True)
    assert (
        await async_client.patch(f"{BASE}/letters/{warning_id}", json={"body": "Tampered"})
    ).status_code == 403
    assert (await async_client.post(f"{BASE}/letters/{warning_id}/issue")).status_code == 403
    assert (await async_client.get(f"{BASE}/letters/{warning_id}")).json()["can_manage"] is False

    # Decider issues warning letter -> active_until set, employee now sees closed outcome.
    as_actor(DECIDER_ID)
    issued_warning = await async_client.post(f"{BASE}/letters/{warning_id}/issue")
    assert issued_warning.status_code == 200, issued_warning.text
    assert issued_warning.json()["number"].startswith("WRN/")
    after_issue = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert after_issue["is_active"] is True
    assert after_issue["active_until"] == add_calendar_months(_ist_today(), 12).isoformat()

    # Reporter cannot replace the issued warning even as superuser, and cannot withdraw after decision.
    as_actor(REPORTER_ID, is_superuser=True)
    assert (await async_client.post(f"{BASE}/letters/{warning_id}/replace")).status_code == 403
    assert (
        await async_client.post(f"{BASE}/disciplinary-cases/{case['id']}/withdraw", json={"reason": "Oops"})
    ).status_code == 403

    # Nor cancel somebody else's replacement of it.
    as_actor(DECIDER_ID)
    replacement_id = (await async_client.post(f"{BASE}/letters/{warning_id}/replace")).json()["id"]
    as_actor(REPORTER_ID, is_superuser=True)
    assert (await async_client.post(f"{BASE}/letters/{replacement_id}/cancel")).status_code == 403
    as_actor(DECIDER_ID)
    assert (await async_client.post(f"{BASE}/letters/{replacement_id}/cancel")).status_code == 200

    # Employee now sees closed outcome.
    as_actor(EMP_USER_ID, perms=frozenset())
    my_closed = (await async_client.get(f"{BASE}/workers/me/disciplinary-cases/{case['id']}")).json()
    assert my_closed["status"] == "closed"
    assert my_closed["decision"] == "written_warning"
    assert my_closed["decision_reason"] == "Unexcused late arrivals on three days."
    assert my_closed["is_active"] is True

    # Timeline has zero mention of disciplinary cases.
    timeline_events = (
        await db_session.execute(select(WorkerTimelineEvent).where(WorkerTimelineEvent.worker_id == worker.id))
    ).scalars().all()
    assert timeline_events == []


async def test_decide_due_date_boundary_in_kolkata_midnight(async_client, db_session, fakes, monkeypatch):
    worker = await make_worker(db_session)
    monkeypatch.setattr(cases_service, "datetime", FrozenDatetime)
    # Issuing the notice checks the due date by the letters service's own clock.
    monkeypatch.setattr(letters_service, "datetime", FrozenDatetime)

    # 2026-12-24 10:00 IST (04:30 UTC)
    FrozenDatetime._now_utc = datetime(2026, 12, 24, 4, 30, tzinfo=timezone.utc)
    as_actor(REPORTER_ID)
    case = await _create_case(async_client, worker.id, incident_date="2026-12-22")
    due = date(2026, 12, 25)
    asked = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation", json={"reply_due_date": due.isoformat()}
    )
    assert asked.status_code == 200
    notice_id = await _letter_id_of(asked.json(), "explanation_notice")
    assert (await async_client.post(f"{BASE}/letters/{notice_id}/issue")).status_code == 200

    # Before due date (2026-12-24): refused.
    as_actor(DECIDER_ID)
    assert (
        await async_client.post(
            f"{BASE}/disciplinary-cases/{case['id']}/decide", json={"decision": "no_action", "reason": "Too early"}
        )
    ).status_code == 409

    # On due date at 23:55 IST (18:25 UTC on Dec 25): still refused!
    FrozenDatetime._now_utc = datetime(2026, 12, 25, 18, 25, tzinfo=timezone.utc)
    assert (
        await async_client.post(
            f"{BASE}/disciplinary-cases/{case['id']}/decide", json={"decision": "no_action", "reason": "Still due day"}
        )
    ).status_code == 409

    # Day after due date at 00:05 IST (18:35 UTC on Dec 25): ALLOWED!
    FrozenDatetime._now_utc = datetime(2026, 12, 25, 18, 35, tzinfo=timezone.utc)
    fakes["notices"].clear()
    ok = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/decide", json={"decision": "no_action", "reason": "No reply received"}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "decided"
    assert ok.json()["decision"] == "no_action"
    assert ok.json()["letters"] == [
        l for l in ok.json()["letters"] if l["letter_type"] == "explanation_notice"
    ]
    assert len(fakes["notices"]) == 1
    assert fakes["notices"][0]["event_type"] == "people.discipline.updated.v1"
    assert fakes["notices"][0]["title"] == "An update is available in My letters"
    assert fakes["notices"][0]["action_url"] == "/people/my-letters"


async def test_own_case_invisible_to_hr_and_superuser(async_client, db_session, fakes):
    hr_worker = await make_worker(db_session, user_id=DECIDER_ID)
    as_actor(REPORTER_ID)
    case = await _create_case(async_client, hr_worker.id)

    for is_super in (False, True):
        as_actor(DECIDER_ID, is_superuser=is_super)
        assert (await async_client.get(f"{BASE}/disciplinary-cases")).json()["data"] == []
        assert (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).status_code == 404
        assert (
            await async_client.patch(f"{BASE}/disciplinary-cases/{case['id']}", json={"description": "Peek"})
        ).status_code == 404
        assert (
            await async_client.post(
                f"{BASE}/disciplinary-cases/{case['id']}/withdraw", json={"reason": "Self withdraw"}
            )
        ).status_code == 404
        assert (
            await async_client.post(
                f"{BASE}/disciplinary-cases",
                json={
                    "worker_id": str(hr_worker.id),
                    "category": "other",
                    "incident_date": _ist_today().isoformat(),
                    "description": "Self report",
                },
            )
        ).status_code == 404


async def test_unit_reach_and_letter_without_discipline_and_second_org(async_client, db_session, fakes):
    worker_a = await make_worker(db_session, unit_id=UNIT_A, user_id=uuid.uuid4())
    worker_b = await make_worker(db_session, unit_id=UNIT_B, user_id=uuid.uuid4())

    as_actor(REPORTER_ID)
    case_a, notice_a = await _open_to_awaiting_reply(async_client, worker_a.id)
    case_b, notice_b = await _open_to_awaiting_reply(async_client, worker_b.id)

    # Letter read across both units, discipline read ONLY in UNIT_A.
    as_actor(
        HR_LETTER_ONLY_ID,
        perms=frozenset([permissions.LETTER_READ, permissions.DISCIPLINE_READ]),
        unit_scopes={
            permissions.LETTER_READ: frozenset([UNIT_A, UNIT_B]),
            permissions.DISCIPLINE_READ: frozenset([UNIT_A]),
        },
    )
    visible_cases = (await async_client.get(f"{BASE}/disciplinary-cases")).json()["data"]
    assert [c["id"] for c in visible_cases] == [case_a["id"]]
    assert (await async_client.get(f"{BASE}/disciplinary-cases/{case_b['id']}")).status_code == 404
    visible_letters = (await async_client.get(f"{BASE}/letters")).json()["data"]
    assert [l["id"] for l in visible_letters] == [notice_a]
    assert (await async_client.get(f"{BASE}/letters/{notice_b}")).status_code == 404

    # Opposite: letter only in UNIT_A, discipline in UNIT_B -> sees NO discipline letters at all!
    as_actor(
        HR_LETTER_ONLY_ID,
        perms=frozenset([permissions.LETTER_READ, permissions.DISCIPLINE_READ]),
        unit_scopes={
            permissions.LETTER_READ: frozenset([UNIT_A]),
            permissions.DISCIPLINE_READ: frozenset([UNIT_B]),
        },
    )
    assert (await async_client.get(f"{BASE}/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters?type=explanation_notice")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters/{notice_a}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{notice_b}")).status_code == 404

    # Member with people.letter.read but NO discipline code sees no discipline letter anywhere or template.
    as_actor(HR_LETTER_ONLY_ID, perms=frozenset([permissions.LETTER_READ]))
    assert (await async_client.get(f"{BASE}/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters?type=explanation_notice")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters/{notice_a}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{notice_a}/file")).status_code == 404
    templates = (await async_client.get(f"{BASE}/letter-templates")).json()
    assert {t["letter_type"] for t in templates} == {"increment"}

    # Unit-scoped discipline.manage cannot edit discipline templates.
    as_actor(
        HR_LETTER_ONLY_ID,
        perms=frozenset([permissions.LETTER_MANAGE, permissions.DISCIPLINE_MANAGE]),
        unit_scopes={permissions.DISCIPLINE_MANAGE: frozenset([UNIT_A])},
    )
    assert (
        await async_client.put(
            f"{BASE}/letter-templates/warning", json={"subject": "W", "body": "Body {{case_code}}"}
        )
    ).status_code == 403
    assert (
        await async_client.post(
            f"{BASE}/letter-templates/warning/preview", json={"subject": "W", "body": "Body {{case_code}}"}
        )
    ).status_code == 403

    # Second organization cannot see anything.
    as_actor(uuid.uuid4(), org_id=OTHER_ORG_ID, is_superuser=True)
    assert (await async_client.get(f"{BASE}/disciplinary-cases")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/disciplinary-cases/{case_a['id']}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters/{notice_a}")).status_code == 404


async def test_failed_issue_double_issue_and_replacement_dates(async_client, db_session, fakes):
    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)
    case = await _create_case(async_client, worker.id)
    due = (_ist_today() + timedelta(days=5)).isoformat()
    asked = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation", json={"reply_due_date": due}
    )
    notice_id = await _letter_id_of(asked.json(), "explanation_notice")

    # Documents down -> issue fails and leaves case & letter untouched.
    fakes["docs"].down = True
    failed = await async_client.post(f"{BASE}/letters/{notice_id}/issue")
    assert failed.status_code == 503
    fakes["docs"].down = False
    still_reported = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert still_reported["status"] == "reported"
    assert still_reported["notice_issued_at"] is None
    assert (await async_client.get(f"{BASE}/letters/{notice_id}")).json()["status"] == "draft"

    # Issue twice -> case updated once, same notice_issued_at and letter number.
    first = await async_client.post(f"{BASE}/letters/{notice_id}/issue")
    assert first.status_code == 200
    after_first = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    second = await async_client.post(f"{BASE}/letters/{notice_id}/issue")
    assert second.status_code == 200
    assert second.json()["number"] == first.json()["number"]
    after_second = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert after_second["notice_issued_at"] == after_first["notice_issued_at"]

    # Replacement draft can be cancelled, and issuing a replacement does not change case dates/status.
    rep1 = await async_client.post(f"{BASE}/letters/{notice_id}/replace")
    assert rep1.status_code == 201
    cancelled_rep = await async_client.post(f"{BASE}/letters/{rep1.json()['id']}/cancel")
    assert cancelled_rep.status_code == 200 and cancelled_rep.json()["status"] == "cancelled"

    rep2 = await async_client.post(f"{BASE}/letters/{notice_id}/replace")
    assert rep2.status_code == 201
    rep2_issued = await async_client.post(f"{BASE}/letters/{rep2.json()['id']}/issue")
    assert rep2_issued.status_code == 200
    after_rep = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert after_rep["notice_issued_at"] == after_first["notice_issued_at"]
    assert after_rep["status"] == "awaiting_reply"

    # Decide and issue warning; replacement of warning keeps warning_issued_at & active_until unchanged.
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (
        await async_client.post(f"{BASE}/workers/me/disciplinary-cases/{case['id']}/reply", json={"text": "Reply"})
    ).status_code == 200
    as_actor(DECIDER_ID)
    decided = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/decide",
        json={"decision": "final_warning", "reason": "Serious breach"},
    )
    warning_id = await _letter_id_of(decided.json(), "warning")
    assert (await async_client.post(f"{BASE}/letters/{warning_id}/issue")).status_code == 200
    w_before = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    w_rep = await async_client.post(f"{BASE}/letters/{warning_id}/replace")
    assert w_rep.status_code == 201
    assert (await async_client.post(f"{BASE}/letters/{w_rep.json()['id']}/issue")).status_code == 200
    w_after = (await async_client.get(f"{BASE}/disciplinary-cases/{case['id']}")).json()
    assert w_after["warning_issued_at"] == w_before["warning_issued_at"]
    assert w_after["active_until"] == w_before["active_until"]


async def test_issuing_notice_after_due_date_passed_is_409(async_client, db_session, fakes):
    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)
    case = await _create_case(async_client, worker.id)
    due = _ist_today() + timedelta(days=1)
    asked = await async_client.post(
        f"{BASE}/disciplinary-cases/{case['id']}/ask-explanation", json={"reply_due_date": due.isoformat()}
    )
    notice_id = await _letter_id_of(asked.json(), "explanation_notice")

    # Move the due date back to today directly in DB to simulate waiting until due date arrives.
    row = await db_session.get(DisciplinaryCase, uuid.UUID(case["id"]))
    row.reply_due_date = _ist_today()
    await db_session.flush()

    res = await async_client.post(f"{BASE}/letters/{notice_id}/issue")
    assert res.status_code == 409
    assert res.json()["code"] == "DUE_DATE_PASSED"


async def test_late_reply_and_reply_after_decision_and_record_reply(async_client, db_session, fakes):
    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)
    case, _ = await _open_to_awaiting_reply(async_client, worker.id, due_days=2)

    # Simulate past due date, no decision yet -> reply_overdue is True, late reply STILL accepted.
    row = await db_session.get(DisciplinaryCase, uuid.UUID(case["id"]))
    row.reply_due_date = _ist_today() - timedelta(days=2)
    await db_session.flush()

    listed = (await async_client.get(f"{BASE}/disciplinary-cases")).json()["data"]
    assert listed[0]["reply_overdue"] is True

    as_actor(EMP_USER_ID, perms=frozenset())
    late = await async_client.post(
        f"{BASE}/workers/me/disciplinary-cases/{case['id']}/reply", json={"text": "Late explanation"}
    )
    assert late.status_code == 200
    assert late.json()["status"] == "under_review"

    # Second case: decide without reply after due date -> reply refused.
    as_actor(REPORTER_ID)
    case2, _ = await _open_to_awaiting_reply(async_client, worker.id, due_days=2)
    row2 = await db_session.get(DisciplinaryCase, uuid.UUID(case2["id"]))
    row2.reply_due_date = _ist_today() - timedelta(days=1)
    await db_session.flush()
    as_actor(DECIDER_ID)
    assert (
        await async_client.post(
            f"{BASE}/disciplinary-cases/{case2['id']}/decide",
            json={"decision": "verbal_warning", "reason": "No reply"},
        )
    ).status_code == 200
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (
        await async_client.post(
            f"{BASE}/workers/me/disciplinary-cases/{case2['id']}/reply", json={"text": "Too late"}
        )
    ).status_code == 409

    # Third case: HR records reply on paper (no employee notice for reply_received).
    as_actor(REPORTER_ID)
    worker_no_login = await make_worker(db_session, user_id=None)
    case3, _ = await _open_to_awaiting_reply(async_client, worker_no_login.id, due_days=5)
    fakes["notices"].clear()
    bad_before = await async_client.post(
        f"{BASE}/disciplinary-cases/{case3['id']}/record-reply",
        json={"text": "Paper", "replied_on": (_ist_today() - timedelta(days=1)).isoformat()},
    )
    assert bad_before.status_code == 422
    bad_future = await async_client.post(
        f"{BASE}/disciplinary-cases/{case3['id']}/record-reply",
        json={"text": "Paper", "replied_on": (_ist_today() + timedelta(days=1)).isoformat()},
    )
    assert bad_future.status_code == 422
    recorded = await async_client.post(
        f"{BASE}/disciplinary-cases/{case3['id']}/record-reply",
        json={"text": "Handed signed note.", "replied_on": _ist_today().isoformat()},
    )
    assert recorded.status_code == 200
    assert recorded.json()["status"] == "replied"
    assert recorded.json()["reply_recorded_by"] == str(REPORTER_ID)
    assert fakes["notices"] == []


async def test_withdraw_cancels_drafts_blocks_issue_replace_and_notifies_only_after_notice(
    async_client, db_session, fakes
):
    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)

    # Case 1: withdrawn before notice issued -> no notice to employee, invisible to employee.
    c1 = await _create_case(async_client, worker.id)
    asked1 = await async_client.post(
        f"{BASE}/disciplinary-cases/{c1['id']}/ask-explanation",
        json={"reply_due_date": (_ist_today() + timedelta(days=5)).isoformat()},
    )
    draft_notice_id = await _letter_id_of(asked1.json(), "explanation_notice")
    fakes["notices"].clear()
    w1 = await async_client.post(f"{BASE}/disciplinary-cases/{c1['id']}/withdraw", json={"reason": "Filed in error"})
    assert w1.status_code == 200
    assert w1.json()["status"] == "withdrawn"
    assert (await async_client.get(f"{BASE}/letters/{draft_notice_id}")).json()["status"] == "cancelled"
    assert (await async_client.post(f"{BASE}/letters/{draft_notice_id}/issue")).status_code == 409
    assert fakes["notices"] == []
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/me/disciplinary-cases/{c1['id']}")).status_code == 404

    # Case 2: notice issued, replacement draft created, then withdrawn -> cancels replacement draft,
    # issued notice stays on file and cannot be replaced, employee gets neutral notice.
    as_actor(REPORTER_ID)
    c2, notice2_id = await _open_to_awaiting_reply(async_client, worker.id)
    rep = await async_client.post(f"{BASE}/letters/{notice2_id}/replace")
    assert rep.status_code == 201
    rep_id = rep.json()["id"]
    fakes["notices"].clear()
    w2 = await async_client.post(f"{BASE}/disciplinary-cases/{c2['id']}/withdraw", json={"reason": "Resolved"})
    assert w2.status_code == 200
    assert (await async_client.get(f"{BASE}/letters/{rep_id}")).json()["status"] == "cancelled"
    assert (await async_client.get(f"{BASE}/letters/{notice2_id}")).json()["status"] == "issued"
    assert (await async_client.post(f"{BASE}/letters/{notice2_id}/replace")).status_code == 409
    assert len(fakes["notices"]) == 1
    assert fakes["notices"][0]["event_type"] == "people.discipline.updated.v1"
    assert fakes["notices"][0]["title"] == "An update is available in My letters"
    assert "resolved" not in fakes["notices"][0]["body"].lower()


async def test_settings_limits_earlier_warnings_and_filed_warning(async_client, db_session, fakes):
    as_actor(DECIDER_ID, perms=ALL_PEOPLE_PERMISSIONS)
    assert (await async_client.get(f"{BASE}/job-description-settings")).json()["warning_active_months"] == 12
    assert (
        await async_client.patch(f"{BASE}/job-description-settings", json={"warning_active_months": 0})
    ).status_code == 422
    assert (
        await async_client.patch(f"{BASE}/job-description-settings", json={"warning_active_months": 61})
    ).status_code == 422
    updated = await async_client.patch(f"{BASE}/job-description-settings", json={"warning_active_months": 6})
    assert updated.status_code == 200 and updated.json()["warning_active_months"] == 6

    worker = await make_worker(db_session)
    as_actor(REPORTER_ID)
    c1, _ = await _open_to_awaiting_reply(async_client, worker.id)
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (
        await async_client.post(f"{BASE}/workers/me/disciplinary-cases/{c1['id']}/reply", json={"text": "R1"})
    ).status_code == 200
    as_actor(DECIDER_ID)
    d1 = await async_client.post(
        f"{BASE}/disciplinary-cases/{c1['id']}/decide",
        json={"decision": "verbal_warning", "reason": "First warning"},
    )
    assert d1.json()["active_months"] == 6
    w1_id = await _letter_id_of(d1.json(), "warning")
    assert (await async_client.post(f"{BASE}/letters/{w1_id}/issue")).status_code == 200

    # Active filter returns c1.
    assert [c["id"] for c in (await async_client.get(f"{BASE}/disciplinary-cases?active=true")).json()["data"]] == [
        c1["id"]
    ]
    assert (await async_client.get(f"{BASE}/disciplinary-cases?active=false")).json()["data"] == []

    # Second case shows c1 in earlier_active_warnings.
    as_actor(REPORTER_ID)
    c2 = await _create_case(async_client, worker.id)
    assert [w["code"] for w in c2["earlier_active_warnings"]] == [c1["code"]]

    # Filing an old warning scan obeys discipline manage permission.
    scan = {"file_name": "old-warning.pdf", "content_base64": base64.b64encode(PDF_SAMPLE).decode()}
    as_actor(HR_LETTER_ONLY_ID, perms=frozenset([permissions.LETTER_MANAGE]))
    denied_file = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "warning",
            "subject": "Old warning",
            "letter_date": "2023-05-01",
            "file": scan,
        },
    )
    assert denied_file.status_code == 404

    as_actor(DECIDER_ID)
    ok_file = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "warning",
            "subject": "Old warning",
            "letter_date": "2023-05-01",
            "file": scan,
        },
    )
    assert ok_file.status_code == 201 and ok_file.json()["status"] == "filed"


async def test_case_open_access_log_persists_per_request(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'disc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def one_session():
        async with factory() as session:
            yield session

    worker_id = uuid.uuid4()
    async with factory() as seed:
        seed.add(
            Worker(
                id=worker_id,
                organization_id=TEST_ORG_ID,
                user_id=EMP_USER_ID,
                worker_code="EMP-LOG-1",
                first_name="Sam",
                last_name="Rao",
                work_email="sam.rao@company.com",
                designation="Analyst",
                date_of_joining=date(2024, 1, 1),
            )
        )
        await seed.commit()

    actor = Actor(
        user_id=DECIDER_ID,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Decider",
        permissions=HR_ALL_PERMS,
    )
    app.dependency_overrides[get_db] = one_session
    app.dependency_overrides[get_actor] = lambda: actor
    app.dependency_overrides[get_identity_client] = FakeIdentity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                f"{BASE}/disciplinary-cases",
                json={
                    "worker_id": str(worker_id),
                    "category": "policy_breach",
                    "incident_date": date.today().isoformat(),
                    "description": "Shared badge",
                },
            )
            assert created.status_code == 201, created.text
            case_id = created.json()["id"]
            opened = await client.get(f"{BASE}/disciplinary-cases/{case_id}")
            assert opened.status_code == 200
    finally:
        app.dependency_overrides.clear()

    async with factory() as verify:
        logs = (
            await verify.execute(
                select(SensitiveAccessLog).where(SensitiveAccessLog.target == f"case:{case_id}")
            )
        ).scalars().all()
        assert len(logs) == 1
        assert logs[0].actor_user_id == DECIDER_ID
        assert logs[0].action == "open"
    await engine.dispose()
