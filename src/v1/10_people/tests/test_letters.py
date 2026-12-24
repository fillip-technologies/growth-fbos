"""
HR letters tests (L2, L3, L4): formatting, escaping, templates, drafting from raises, issuing with
safe failure recovery, idempotency, issue-many, replace, cancel, acknowledgements, filed scans,
access rules (including separate pay/letter unit scopes), employee self-service, notices, and
access logging.
"""

import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import Optional
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from dependencies import get_actor, get_documents_client, get_revenue_client
from exceptions import DocumentsUnavailableError, LetterheadUnavailableError, PeopleServiceError
from main import app
from models.hr_letter import HrLetter, LetterAcknowledgement
from models.payroll import SalaryStructure
from models.progression import CompensationRevision
from models.worker import SensitiveAccessLog, Worker, WorkerTimelineEvent
import permissions
from schemas.progression import CompensationRevisionCreate
from services import letter_access, letter_drafts, letter_pdf, letters as letters_service, notification_client, progression_service
from services.documents_client import DocumentsClient, FileLink
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from services.letter_pdf import LetterPage, letter_html
from services.letter_types import format_money
from services.revenue_client import RevenueClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")
PDF_SAMPLE = b"%PDF-1.4\n%sample\n"
PNG_SAMPLE = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG_SAMPLE = b"\xff\xd8\xff\xe0" + b"\x00" * 16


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
        self.calls: list[uuid.UUID] = []

    async def letterhead_images(self, organization_id: uuid.UUID) -> Optional[dict]:
        self.calls.append(organization_id)
        if self.down:
            raise LetterheadUnavailableError()
        return self.images


@pytest.fixture
def fakes(identity):
    docs = FakeDocuments()
    rev = FakeRevenue()
    org_names: dict[uuid.UUID, Optional[str]] = {TEST_ORG_ID: "Acme Pvt Ltd", OTHER_ORG_ID: "Other Corp"}

    async def fake_org_name(org_id: uuid.UUID) -> Optional[str]:
        return org_names.get(org_id)

    identity.organization_name = fake_org_name
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    identity.timezones[OTHER_ORG_ID] = "Asia/Kolkata"

    app.dependency_overrides[get_documents_client] = lambda: docs
    app.dependency_overrides[get_revenue_client] = lambda: rev
    yield docs, rev, org_names
    app.dependency_overrides.pop(get_documents_client, None)
    app.dependency_overrides.pop(get_revenue_client, None)


@pytest.fixture
def notices(monkeypatch):
    sent: list[dict] = []

    def capture(organization_id, recipient_ids, **kw):
        sent.append({"organization_id": organization_id, "recipient_ids": list(recipient_ids), **kw})

    monkeypatch.setattr(notification_client.notification_client, "notify", capture)
    return sent


def _as_actor(actor: Actor):
    async def override():
        return actor

    app.dependency_overrides[get_actor] = override


async def _make_worker(
    session,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_id: Optional[uuid.UUID] = None,
    unit_id: Optional[uuid.UUID] = None,
    first_name: str = "Asha",
    last_name: str = "Verma",
    designation: str = "Software Engineer",
    worker_code: Optional[str] = None,
    annual_ctc: Optional[Decimal] = Decimal("600000.00"),
    currency: str = "INR",
) -> Worker:
    worker = Worker(
        id=uuid.uuid4(),
        organization_id=org_id,
        user_id=user_id,
        unit_id=unit_id,
        worker_code=worker_code or f"EMP-{uuid.uuid4().hex[:6]}",
        first_name=first_name,
        last_name=last_name,
        work_email=f"{uuid.uuid4().hex[:8]}@example.com",
        designation=designation,
        date_of_joining=date(2024, 1, 1),
        status="active",
    )
    session.add(worker)
    await session.flush()
    if annual_ctc is not None:
        monthly = (annual_ctc / Decimal("12")).quantize(Decimal("0.01"))
        session.add(
            SalaryStructure(
                organization_id=org_id,
                worker_id=worker.id,
                currency=currency,
                basic_salary=monthly,
                hra=Decimal("0.00"),
                special_allowance=Decimal("0.00"),
                pf_deduction=Decimal("0.00"),
                pt_deduction=Decimal("0.00"),
                tds_tax=Decimal("0.00"),
                gross_monthly=monthly,
                annual_ctc=annual_ctc,
                effective_from=date(2024, 1, 1),
                is_current=True,
            )
        )
        await session.flush()
    return worker


async def _apply_raise(session, worker: Worker, new_ctc: Decimal = Decimal("690000.00")) -> CompensationRevision:
    rev = await progression_service.record_compensation_revision(
        session,
        worker.organization_id,
        worker.id,
        TEST_USER_ID,
        CompensationRevisionCreate(
            revision_type="annual_appraisal",
            previous_annual_ctc=Decimal("600000.00"),
            new_annual_ctc=new_ctc,
            effective_date=date(2026, 4, 1),
            notes="Annual hike",
        ),
    )
    await session.commit()
    return rev


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# --- Formatting & escaping ---------------------------------------------------------------------


async def test_money_format_lakh_and_other_currency():
    assert format_money(Decimal("1234567"), "INR") == "₹12,34,567"
    assert format_money(Decimal("1234567.5"), "INR") == "₹12,34,567.50"
    assert format_money(Decimal("500"), "INR") == "₹500"
    assert format_money(Decimal("1234567"), "USD") == "USD 1,234,567"


async def test_html_escapes_script_and_blocks_file_urls():
    page = LetterPage(
        company_name='Acme <b>&</b> Co',
        to_lines=("<script>alert(1)</script>", "Engineer"),
        subject="Salary <script>x</script>",
        body="Read file:///etc/passwd\n\n<img src=file:///etc/passwd onerror=alert(2)>",
        dated=date(2026, 4, 1),
        number="INC/2026/0001",
        draft=True,
    )
    html = letter_html(page)
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "&lt;img src=file:///etc/passwd onerror=alert(2)&gt;" in html
    assert "Acme &lt;b&gt;&amp;&lt;/b&gt; Co" in html

    pdf_bytes = await letter_pdf.draw(page)
    assert pdf_bytes.startswith(b"%PDF")


# --- L4: drafting from raises ------------------------------------------------------------------


async def test_raise_drafts_one_increment_letter_and_non_raises_draft_none(db_session):
    worker = await _make_worker(db_session, annual_ctc=Decimal("600000.00"))
    rev = await _apply_raise(db_session, worker, Decimal("690000.00"))

    letters = (
        await db_session.execute(select(HrLetter).where(HrLetter.worker_id == worker.id))
    ).scalars().all()
    assert len(letters) == 1
    letter = letters[0]
    assert letter.status == "draft"
    assert letter.source_type == "compensation_revision"
    assert letter.source_id == rev.id
    assert "₹6,00,000" in letter.body
    assert "₹6,90,000" in letter.body
    assert "₹90,000" in letter.body
    assert "15%" in letter.body

    # Pay cut creates no draft.
    await progression_service.record_compensation_revision(
        db_session,
        worker.organization_id,
        worker.id,
        TEST_USER_ID,
        CompensationRevisionCreate(
            revision_type="correction",
            previous_annual_ctc=Decimal("690000.00"),
            new_annual_ctc=Decimal("650000.00"),
            effective_date=date(2026, 5, 1),
        ),
    )
    # First salary (no previous salary structure and previous_annual_ctc == 0) creates no draft.
    new_worker = await _make_worker(db_session, annual_ctc=None)
    await progression_service.record_compensation_revision(
        db_session,
        new_worker.organization_id,
        new_worker.id,
        TEST_USER_ID,
        CompensationRevisionCreate(
            revision_type="joining",
            previous_annual_ctc=Decimal("0.00"),
            new_annual_ctc=Decimal("500000.00"),
            effective_date=date(2026, 5, 1),
        ),
    )
    await db_session.commit()
    all_letters = (await db_session.execute(select(HrLetter))).scalars().all()
    assert len(all_letters) == 1


async def test_forced_letter_failure_leaves_raise_applied(db_session, monkeypatch):
    worker = await _make_worker(db_session, annual_ctc=Decimal("600000.00"))

    async def boom(*args, **kwargs):
        raise SQLAlchemyError("simulated letter failure")

    monkeypatch.setattr(letter_drafts, "draft_increment_letter", boom)
    rev = await _apply_raise(db_session, worker, Decimal("720000.00"))

    stored_rev = await db_session.get(CompensationRevision, rev.id)
    assert stored_rev is not None
    assert stored_rev.new_annual_ctc == Decimal("720000.00")
    letters = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev.id))).scalars().all()
    assert letters == []


async def test_manual_draft_for_old_raise_and_rejections(async_client, db_session, fakes):
    worker = await _make_worker(db_session, annual_ctc=Decimal("600000.00"))
    # Insert an old raise directly (no letter drafted).
    old_raise = CompensationRevision(
        organization_id=TEST_ORG_ID,
        worker_id=worker.id,
        revision_type="annual_appraisal",
        previous_annual_ctc=Decimal("500000.00"),
        new_annual_ctc=Decimal("600000.00"),
        effective_date=date(2025, 4, 1),
        approved_by=TEST_USER_ID,
    )
    pay_cut = CompensationRevision(
        organization_id=TEST_ORG_ID,
        worker_id=worker.id,
        revision_type="correction",
        previous_annual_ctc=Decimal("600000.00"),
        new_annual_ctc=Decimal("550000.00"),
        effective_date=date(2025, 6, 1),
        approved_by=TEST_USER_ID,
    )
    db_session.add_all([old_raise, pay_cut])
    await db_session.commit()

    created = await async_client.post(f"{BASE}/letters", json={"revision_id": str(old_raise.id)})
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "draft"

    dup = await async_client.post(f"{BASE}/letters", json={"revision_id": str(old_raise.id)})
    assert dup.status_code == 409

    bad = await async_client.post(f"{BASE}/letters", json={"revision_id": str(pay_cut.id)})
    assert bad.status_code == 422


# --- Issue, failure recovery, idempotency, issue-many, notices ---------------------------------


async def test_issue_letter_uses_snapshot_fields_and_sends_neutral_notice(async_client, db_session, fakes, notices):
    docs, rev, _ = fakes
    emp_user = uuid.uuid4()
    worker = await _make_worker(
        db_session, user_id=emp_user, first_name="Asha", last_name="Verma", designation="Software Engineer"
    )
    revision = await _apply_raise(db_session, worker)
    letter = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == revision.id))).scalar_one()

    # Change live worker name and designation after drafting: PDF must use letter.fields snapshot.
    worker.first_name = "ChangedName"
    worker.designation = "ChangedTitle"
    await db_session.commit()

    preview = await async_client.get(f"{BASE}/letters/{letter.id}/preview")
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "application/pdf"
    assert preview.headers["cache-control"] == "no-store"
    assert preview.content.startswith(b"%PDF")

    issued = await async_client.post(f"{BASE}/letters/{letter.id}/issue")
    assert issued.status_code == 200, issued.text
    body = issued.json()
    assert body["status"] == "issued"
    assert body["number"] == f"INC/{datetime.now(timezone.utc).year}/0001"
    assert "Acme Pvt Ltd" in body["body"]
    assert "{{company_name}}" not in body["body"]
    assert body["has_file"] is True

    # Stored document title has no employee name or amounts.
    assert len(docs.stored) == 1
    stored = next(iter(docs.stored.values()))
    assert stored["title"] == f"Increment letter {body['number']}"
    assert "Asha" not in stored["title"]
    assert "6,90,000" not in stored["title"]
    assert body["file_sha256"] == hashlib.sha256(stored["content"]).hexdigest()

    # CompensationRevision links to the issued document.
    await db_session.refresh(revision)
    assert revision.increment_letter_doc_id == next(iter(docs.stored.keys()))

    # Issuing twice is idempotent: one file, one number, one notice.
    again = await async_client.post(f"{BASE}/letters/{letter.id}/issue")
    assert again.status_code == 200
    assert again.json()["number"] == body["number"]
    assert len(docs.stored) == 1
    assert len(notices) == 1

    # Notice has neutral text and no pay, type, or name.
    note = notices[0]
    assert note["event_type"] == "people.letter.issued.v1"
    assert note["roles"] == {"affected_user": [emp_user]}
    assert note["title"] == "You have a new letter"
    assert note["action_url"] == "/people/my-letters"
    blob = f"{note['title']} {note['body']} {note['data']}"
    for forbidden in ("increment", "salary", "6,90,000", "690000", "Asha", "ChangedName", "INC/"):
        assert forbidden.lower() not in blob.lower()

    # No timeline event created for issuing the letter.
    events = (
        await db_session.execute(
            select(WorkerTimelineEvent).where(WorkerTimelineEvent.worker_id == worker.id)
        )
    ).scalars().all()
    assert all("letter" not in e.title.lower() for e in events)

    # Opening the file logs SensitiveAccessLog.
    link = await async_client.get(f"{BASE}/letters/{letter.id}/file")
    assert link.status_code == 200
    assert link.json()["url"].startswith("https://docs.example.test/")
    logs = (
        await db_session.execute(
            select(SensitiveAccessLog).where(
                SensitiveAccessLog.worker_id == worker.id,
                SensitiveAccessLog.target == f"letter:{letter.id}",
                SensitiveAccessLog.action == "open",
            )
        )
    ).scalars().all()
    assert len(logs) == 1


async def test_letterhead_or_documents_down_keeps_draft_and_does_not_use_number(async_client, db_session, fakes, notices):
    docs, rev, org_names = fakes
    worker = await _make_worker(db_session, user_id=None)  # no login -> no notice
    revision = await _apply_raise(db_session, worker)
    letter = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == revision.id))).scalar_one()
    letter_id = letter.id

    # Missing company name -> 409
    org_names[TEST_ORG_ID] = None
    assert (await async_client.post(f"{BASE}/letters/{letter_id}/issue")).status_code == 409
    org_names[TEST_ORG_ID] = "Acme Pvt Ltd"

    # Revenue down -> 503, still draft, no number used
    rev.down = True
    r1 = await async_client.post(f"{BASE}/letters/{letter_id}/issue")
    assert r1.status_code == 503
    rev.down = False

    # Documents down -> 503, still draft, no number used
    docs.down = True
    r2 = await async_client.post(f"{BASE}/letters/{letter_id}/issue")
    assert r2.status_code == 503
    docs.down = False

    await db_session.refresh(letter)
    assert letter.status == "draft"
    assert letter.number is None

    # First successful issue still gets 0001.
    r3 = await async_client.post(f"{BASE}/letters/{letter_id}/issue")
    assert r3.status_code == 200, r3.text
    assert r3.json()["number"].endswith("/0001")
    # Worker has no login -> no notification sent.
    assert notices == []


async def test_issue_many_deduplicates_and_isolates_failures(async_client, db_session, fakes):
    w1 = await _make_worker(db_session)
    w2 = await _make_worker(db_session)
    rev1 = await _apply_raise(db_session, w1)
    rev2 = await _apply_raise(db_session, w2)
    l1 = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev1.id))).scalar_one()
    l2 = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev2.id))).scalar_one()

    # Make l2 incomplete by adding an unfilled placeholder.
    patch = await async_client.patch(f"{BASE}/letters/{l2.id}", json={"body": "Hello {{designation}} {{old_ctc}}"})
    assert patch.status_code == 200
    assert "old_ctc" in patch.json()["missing_fields"]
    missing_id = uuid.uuid4()

    res = await async_client.post(
        f"{BASE}/letters/issue-many",
        json={"letter_ids": [str(l1.id), str(l1.id), str(l2.id), str(missing_id)]},
    )
    assert res.status_code == 200, res.text
    results = res.json()["results"]
    assert len(results) == 3  # duplicate l1 ignored
    assert results[0]["ok"] is True and results[0]["number"].endswith("/0001")
    assert results[1]["ok"] is False and results[1]["error_code"] == "LETTER_INCOMPLETE"
    assert results[2]["ok"] is False and results[2]["error_code"] == "LETTER_NOT_FOUND"


# --- Replace, cancel, template immutability ----------------------------------------------------


async def test_replace_flow_keeps_one_live_letter_and_template_edit_preserves_issued(async_client, db_session, fakes):
    docs, _, _ = fakes
    worker = await _make_worker(db_session)
    revision = await _apply_raise(db_session, worker)
    old = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == revision.id))).scalar_one()

    issued_old = (await async_client.post(f"{BASE}/letters/{old.id}/issue")).json()
    old_sha = issued_old["file_sha256"]
    old_body = issued_old["body"]

    # Edit template: issued letter text, file and sha256 stay identical.
    tpl = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Revised CTC", "body": "Congrats {{employee_name}}, new CTC {{new_ctc}} at {{company_name}}."},
    )
    assert tpl.status_code == 200
    assert tpl.json()["version"] == 1
    assert tpl.json()["is_default"] is False

    fetched_old = (await async_client.get(f"{BASE}/letters/{old.id}")).json()
    assert fetched_old["body"] == old_body
    assert fetched_old["file_sha256"] == old_sha

    # Replace creates a draft copy; a second replace is 409; old stays issued until new is issued.
    rep = await async_client.post(f"{BASE}/letters/{old.id}/replace")
    assert rep.status_code == 201, rep.text
    rep_id = rep.json()["id"]
    assert rep.json()["replaces_id"] == str(old.id)
    assert (await async_client.post(f"{BASE}/letters/{old.id}/replace")).status_code == 409
    assert (await async_client.get(f"{BASE}/letters/{old.id}")).json()["status"] == "issued"

    # Issue replacement: old becomes replaced (live_key cleared), new takes source live_key.
    await async_client.patch(f"{BASE}/letters/{rep_id}", json={"body": "Corrected letter for Asha."})
    issued_new = (await async_client.post(f"{BASE}/letters/{rep_id}/issue")).json()
    assert issued_new["status"] == "issued"
    assert issued_new["number"].endswith("/0002")

    await db_session.refresh(old)
    new_row = await db_session.get(HrLetter, uuid.UUID(rep_id))
    assert old.status == "replaced"
    assert old.live_key is None
    assert new_row.live_key == f"compensation_revision:{revision.id}"

    # Still cannot draft a second letter for the same revision.
    assert (await async_client.post(f"{BASE}/letters", json={"revision_id": str(revision.id)})).status_code == 409

    # replaced_by_id exposed on old letter.
    assert (await async_client.get(f"{BASE}/letters/{old.id}")).json()["replaced_by_id"] == rep_id


async def test_cancel_draft_frees_live_key(async_client, db_session, fakes):
    worker = await _make_worker(db_session)
    revision = await _apply_raise(db_session, worker)
    draft = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == revision.id))).scalar_one()

    cancelled = await async_client.post(f"{BASE}/letters/{draft.id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    recreated = await async_client.post(f"{BASE}/letters", json={"revision_id": str(revision.id)})
    assert recreated.status_code == 201


async def test_templates_validation_preview_and_delete(async_client, db_session, fakes):
    listing = await async_client.get(f"{BASE}/letter-templates")
    assert listing.status_code == 200
    assert listing.json()[0]["letter_type"] == "increment"
    assert listing.json()[0]["is_default"] is True

    bad_field = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Hi", "body": "Hello {{unknown_field}}"},
    )
    assert bad_field.status_code == 422

    non_written = await async_client.put(
        f"{BASE}/letter-templates/offer",
        json={"subject": "Offer", "body": "Welcome"},
    )
    assert non_written.status_code == 422

    put1 = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Hike", "body": "Dear {{employee_name}}, {{new_ctc}}."},
    )
    assert put1.status_code == 200 and put1.json()["version"] == 1
    put2 = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Hike v2", "body": "Dear {{employee_name}}, {{new_ctc}}!"},
    )
    assert put2.status_code == 200 and put2.json()["version"] == 2

    preview = await async_client.post(
        f"{BASE}/letter-templates/increment/preview",
        json={"subject": "Hike", "body": "Dear {{employee_name}}, {{new_ctc}}."},
    )
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "application/pdf"
    assert preview.content.startswith(b"%PDF")

    deleted = await async_client.delete(f"{BASE}/letter-templates/increment")
    assert deleted.status_code == 204
    after = await async_client.get(f"{BASE}/letter-templates")
    assert after.json()[0]["is_default"] is True
    assert after.json()[0]["version"] == 0

    # Unit-limited LETTER_MANAGE cannot edit templates.
    unit_hr = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Unit HR",
        permissions=frozenset([permissions.LETTER_READ, permissions.LETTER_MANAGE]),
        unit_scopes={permissions.LETTER_MANAGE: frozenset([uuid.uuid4()])},
    )
    _as_actor(unit_hr)
    assert (
        await async_client.put(f"{BASE}/letter-templates/increment", json={"subject": "X", "body": "Y"})
    ).status_code == 403


# --- Access control & employee self-service ----------------------------------------------------


async def test_separate_pay_and_letter_unit_reaches(async_client, db_session, fakes):
    unit_a, unit_b, unit_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    w_a = await _make_worker(db_session, unit_id=unit_a)
    w_b = await _make_worker(db_session, unit_id=unit_b)
    w_c = await _make_worker(db_session, unit_id=unit_c)
    r_a, r_b, r_c = await _apply_raise(db_session, w_a), await _apply_raise(db_session, w_b), await _apply_raise(db_session, w_c)
    l_a = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == r_a.id))).scalar_one()
    l_b = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == r_b.id))).scalar_one()
    l_c = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == r_c.id))).scalar_one()

    # Non-pay filed letter in unit A is visible with LETTER_READ over A even without pay access in A.
    filed_res = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(w_a.id),
            "letter_type": "confirmation",
            "subject": "Old confirmation",
            "letter_date": "2024-06-01",
            "file": {"file_name": "conf.pdf", "content_base64": _b64(PDF_SAMPLE)},
        },
    )
    assert filed_res.status_code == 201, filed_res.text
    conf_id = filed_res.json()["id"]

    # Plain member gets 403 on HR routes.
    _as_actor(Actor(user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Member"))
    assert (await async_client.get(f"{BASE}/letters")).status_code == 403

    # HR with LETTER_READ on {A, C} and COMPENSATION_READ on {B, C}: only C's increment letter is visible.
    scoped_hr = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Scoped HR",
        permissions=frozenset([permissions.LETTER_READ, permissions.COMPENSATION_READ]),
        unit_scopes={
            permissions.LETTER_READ: frozenset([unit_a, unit_c]),
            permissions.COMPENSATION_READ: frozenset([unit_b, unit_c]),
        },
    )
    _as_actor(scoped_hr)
    assert (await async_client.get(f"{BASE}/letters/{l_a.id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{l_b.id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{l_c.id}")).status_code == 200
    assert (await async_client.get(f"{BASE}/letters/{conf_id}")).status_code == 200
    listed_ids = {row["id"] for row in (await async_client.get(f"{BASE}/letters")).json()["data"]}
    assert listed_ids == {str(l_c.id), conf_id}

    # HR without any COMPENSATION_READ sees confirmation only, not increment.
    no_pay_hr = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="No Pay HR",
        permissions=frozenset([permissions.LETTER_READ, permissions.LETTER_MANAGE]),
    )
    _as_actor(no_pay_hr)
    assert (await async_client.get(f"{BASE}/letters/{l_a.id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{conf_id}")).status_code == 200
    # Filing an offer letter (pay type) without COMPENSATION_MANAGE is 404.
    denied_offer = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(w_a.id),
            "letter_type": "offer",
            "subject": "Old offer",
            "letter_date": "2024-01-01",
            "file": {"file_name": "offer.pdf", "content_base64": _b64(PDF_SAMPLE)},
        },
    )
    assert denied_offer.status_code == 404

    # Second organization sees nothing.
    _as_actor(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=OTHER_ORG_ID,
            user_type="client_admin",
            name="Other Admin",
            is_superuser=True,
            permissions=ALL_PEOPLE_PERMISSIONS,
        )
    )
    assert (await async_client.get(f"{BASE}/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/letters/{l_c.id}")).status_code == 404


async def test_own_draft_hidden_from_hr_and_own_writes_refused(async_client, db_session, fakes):
    hr_user = uuid.uuid4()
    hr_worker = await _make_worker(db_session, user_id=hr_user)
    rev = await _apply_raise(db_session, hr_worker)
    own_draft = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev.id))).scalar_one()
    own_draft_id = own_draft.id

    # Someone else issues it later; first check HR cannot see own draft.
    hr_actor = Actor(
        user_id=hr_user,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="HR Person",
        permissions=frozenset([
            permissions.LETTER_READ,
            permissions.LETTER_MANAGE,
            permissions.COMPENSATION_READ,
            permissions.COMPENSATION_MANAGE,
        ]),
    )
    _as_actor(hr_actor)
    assert (await async_client.get(f"{BASE}/letters/{own_draft_id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters")).json()["data"] == []
    assert (await async_client.post(f"{BASE}/letters/{own_draft_id}/issue")).status_code == 404

    # Another HR issues the letter; now the HR person can read it, but still cannot write/replace it.
    other_hr = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="client_admin",
        name="Other HR",
        is_superuser=True,
        permissions=ALL_PEOPLE_PERMISSIONS,
    )
    _as_actor(other_hr)
    assert (await async_client.post(f"{BASE}/letters/{own_draft_id}/issue")).status_code == 200

    _as_actor(hr_actor)
    assert (await async_client.get(f"{BASE}/letters/{own_draft_id}")).status_code == 200
    assert (await async_client.post(f"{BASE}/letters/{own_draft_id}/replace")).status_code == 403


async def test_employee_self_service_acknowledgement_and_hidden_hr_note(async_client, db_session, fakes):
    emp_user = uuid.uuid4()
    other_user = uuid.uuid4()
    worker = await _make_worker(db_session, user_id=emp_user)
    rev = await _apply_raise(db_session, worker)
    letter = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev.id))).scalar_one()

    # Employee cannot see draft.
    emp_actor = Actor(user_id=emp_user, organization_id=TEST_ORG_ID, user_type="employee", name="Asha")
    _as_actor(emp_actor)
    assert (await async_client.get(f"{BASE}/workers/me/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/workers/me/letters/{letter.id}")).status_code == 404

    # Admin issues the letter, records refusal with note & witness.
    admin = Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="client_admin",
        name="Admin",
        is_superuser=True,
        permissions=ALL_PEOPLE_PERMISSIONS,
    )
    _as_actor(admin)
    issued = (await async_client.post(f"{BASE}/letters/{letter.id}/issue")).json()

    # Refusal requires note and witness_name.
    assert (
        await async_client.post(f"{BASE}/letters/{letter.id}/record-acknowledgement", json={"method": "refused"})
    ).status_code == 422
    # Date in future or before issue date rejected.
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    last_year = (date.today() - timedelta(days=365)).isoformat()
    assert (
        await async_client.post(
            f"{BASE}/letters/{letter.id}/record-acknowledgement",
            json={"method": "paper", "acknowledged_on": tomorrow},
        )
    ).status_code == 422
    assert (
        await async_client.post(
            f"{BASE}/letters/{letter.id}/record-acknowledgement",
            json={"method": "paper", "acknowledged_on": last_year},
        )
    ).status_code == 422

    refused = await async_client.post(
        f"{BASE}/letters/{letter.id}/record-acknowledgement",
        json={"method": "refused", "note": "Private HR note", "witness_name": "Ravi Witness"},
    )
    assert refused.status_code == 200, refused.text
    assert refused.json()["status"] == "refused"

    # Another employee cannot see or acknowledge it.
    _as_actor(Actor(user_id=other_user, organization_id=TEST_ORG_ID, user_type="employee", name="Other"))
    assert (await async_client.get(f"{BASE}/workers/me/letters/{letter.id}")).status_code == 404
    assert (await async_client.post(f"{BASE}/workers/me/letters/{letter.id}/acknowledge")).status_code == 404

    # HR cannot acknowledge for the employee.
    _as_actor(admin)
    assert (await async_client.post(f"{BASE}/workers/me/letters/{letter.id}/acknowledge")).status_code == 404

    # The employee sees it without fields, source_*, note, or witness_name.
    _as_actor(emp_actor)
    detail = await async_client.get(f"{BASE}/workers/me/letters/{letter.id}")
    assert detail.status_code == 200
    payload = detail.json()
    assert "fields" not in payload
    assert "source_type" not in payload
    assert "source_id" not in payload
    assert "Private HR note" not in detail.text
    assert "Ravi Witness" not in detail.text

    # Employee acknowledges from refused -> acknowledged, storing file_sha256; repeating is idempotent.
    ack1 = await async_client.post(f"{BASE}/workers/me/letters/{letter.id}/acknowledge")
    assert ack1.status_code == 200
    assert ack1.json()["status"] == "acknowledged"
    in_app = [a for a in ack1.json()["acknowledgements"] if a["method"] == "in_app"]
    assert len(in_app) == 1
    assert in_app[0]["file_sha256"] == issued["file_sha256"]

    ack2 = await async_client.post(f"{BASE}/workers/me/letters/{letter.id}/acknowledge")
    assert ack2.status_code == 200
    assert len([a for a in ack2.json()["acknowledgements"] if a["method"] == "in_app"]) == 1

    # Employee opening file logs SensitiveAccessLog.
    link = await async_client.get(f"{BASE}/workers/me/letters/{letter.id}/file")
    assert link.status_code == 200
    logs = (
        await db_session.execute(
            select(SensitiveAccessLog).where(
                SensitiveAccessLog.actor_user_id == emp_user,
                SensitiveAccessLog.target == f"letter:{letter.id}",
                SensitiveAccessLog.action == "open",
            )
        )
    ).scalars().all()
    assert len(logs) == 1


async def test_scan_validation_and_subject_access_refuses_people_letter(async_client, db_session, fakes):
    worker = await _make_worker(db_session)

    # Spoofed .pdf extension with plain text -> 422.
    bad_type = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "confirmation",
            "subject": "Spoofed",
            "letter_date": "2024-06-01",
            "file": {"file_name": "fake.pdf", "content_base64": _b64(b"not a pdf")},
        },
    )
    assert bad_type.status_code == 422

    # Invalid base64 -> 422.
    bad_b64 = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "confirmation",
            "subject": "Bad b64",
            "letter_date": "2024-06-01",
            "file": {"file_name": "ok.pdf", "content_base64": "%%%not-base64%%%"},
        },
    )
    assert bad_b64.status_code == 422

    # >10 MB -> 422.
    too_big = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "confirmation",
            "subject": "Huge",
            "letter_date": "2024-06-01",
            "file": {"file_name": "big.pdf", "content_base64": _b64(b"%PDF-" + b"a" * (10 * 1024 * 1024))},
        },
    )
    assert too_big.status_code == 422

    # Valid PNG and JPEG accepted even with wrong extension.
    png_ok = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "experience",
            "subject": "Old exp",
            "letter_date": "2024-06-01",
            "file": {"file_name": "scan.txt", "content_base64": _b64(PNG_SAMPLE)},
        },
    )
    assert png_ok.status_code == 201 and png_ok.json()["number"] is None
    jpeg_ok = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "other",
            "subject": "Old other",
            "letter_date": "2024-06-01",
            "file": {"file_name": "scan.bin", "content_base64": _b64(JPEG_SAMPLE)},
        },
    )
    assert jpeg_ok.status_code == 201

    # people.letter must stay unknown to /internal/subject-access.
    subject_res = await async_client.get(
        f"{BASE}/internal/subject-access/people.letter/{png_ok.json()['id']}"
    )
    assert subject_res.status_code == 404


# --- Review fixes (1–8) ------------------------------------------------------------------------


async def test_replacement_draft_id_hidden_from_employee_and_self_hr(async_client, db_session, fakes):
    emp_user = uuid.uuid4()
    worker = await _make_worker(db_session, user_id=emp_user)
    revision = await _apply_raise(db_session, worker)
    old = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == revision.id))).scalar_one()

    admin = Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="client_admin",
        name="Admin",
        is_superuser=True,
        permissions=ALL_PEOPLE_PERMISSIONS,
    )
    _as_actor(admin)
    assert (await async_client.post(f"{BASE}/letters/{old.id}/issue")).status_code == 200
    rep = await async_client.post(f"{BASE}/letters/{old.id}/replace")
    assert rep.status_code == 201
    rep_id = rep.json()["id"]

    # Other HR sees the draft replacement's id.
    hr_view = await async_client.get(f"{BASE}/letters/{old.id}")
    assert hr_view.status_code == 200
    assert hr_view.json()["replaced_by_id"] == rep_id

    # Employee side must NOT see replaced_by_id while the replacement is still a draft.
    emp_with_hr = Actor(
        user_id=emp_user,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Asha HR",
        permissions=frozenset([
            permissions.LETTER_READ,
            permissions.LETTER_MANAGE,
            permissions.COMPENSATION_READ,
            permissions.COMPENSATION_MANAGE,
        ]),
    )
    _as_actor(emp_with_hr)
    my_view = await async_client.get(f"{BASE}/workers/me/letters/{old.id}")
    assert my_view.status_code == 200
    assert my_view.json()["replaced_by_id"] is None

    # HR viewing a letter addressed to themself must NOT see the draft replacement's id either.
    own_hr_view = await async_client.get(f"{BASE}/letters/{old.id}")
    assert own_hr_view.status_code == 200
    assert own_hr_view.json()["replaced_by_id"] is None

    # Once the replacement is issued, both views expose replaced_by_id.
    _as_actor(admin)
    assert (await async_client.post(f"{BASE}/letters/{rep_id}/issue")).status_code == 200

    _as_actor(emp_with_hr)
    assert (await async_client.get(f"{BASE}/workers/me/letters/{old.id}")).json()["replaced_by_id"] == rep_id
    assert (await async_client.get(f"{BASE}/letters/{old.id}")).json()["replaced_by_id"] == rep_id


async def test_cancel_filed_letter_hides_from_employee_and_keeps_row_and_file(async_client, db_session, fakes):
    docs, _, _ = fakes
    emp_user = uuid.uuid4()
    worker = await _make_worker(db_session, user_id=emp_user)

    filed = await async_client.post(
        f"{BASE}/letters/filed",
        json={
            "worker_id": str(worker.id),
            "letter_type": "confirmation",
            "subject": "Wrong employee confirmation",
            "letter_date": "2024-06-01",
            "file": {"file_name": "conf.pdf", "content_base64": _b64(PDF_SAMPLE)},
        },
    )
    assert filed.status_code == 201
    filed_id = uuid.UUID(filed.json()["id"])
    stored_row = await db_session.get(HrLetter, filed_id)
    assert stored_row is not None and stored_row.document_id is not None
    doc_id = stored_row.document_id

    # Employee sees the filed letter before cancellation.
    emp_actor = Actor(user_id=emp_user, organization_id=TEST_ORG_ID, user_type="employee", name="Asha")
    _as_actor(emp_actor)
    assert len((await async_client.get(f"{BASE}/workers/me/letters")).json()["data"]) == 1
    assert (await async_client.get(f"{BASE}/workers/me/letters/{filed_id}/file")).status_code == 200

    # Employee with HR manage still cannot cancel a filed letter addressed to themself.
    self_hr = Actor(
        user_id=emp_user,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Asha HR",
        permissions=frozenset([permissions.LETTER_READ, permissions.LETTER_MANAGE]),
    )
    _as_actor(self_hr)
    assert (await async_client.post(f"{BASE}/letters/{filed_id}/cancel")).status_code == 403

    # Admin cancels the filed letter; row and stored file stay intact.
    admin = Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="client_admin",
        name="Admin",
        is_superuser=True,
        permissions=ALL_PEOPLE_PERMISSIONS,
    )
    _as_actor(admin)
    cancelled = await async_client.post(f"{BASE}/letters/{filed_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    await db_session.refresh(stored_row)
    assert stored_row.status == "cancelled"
    assert stored_row.document_id == doc_id
    assert doc_id in docs.stored

    # Cancelled letter disappears from employee side including its file link.
    _as_actor(emp_actor)
    assert (await async_client.get(f"{BASE}/workers/me/letters")).json()["data"] == []
    assert (await async_client.get(f"{BASE}/workers/me/letters/{filed_id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/me/letters/{filed_id}/file")).status_code == 404

    # Issued letters still cannot be cancelled.
    _as_actor(admin)
    rev = await _apply_raise(db_session, worker)
    draft = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == rev.id))).scalar_one()
    assert (await async_client.post(f"{BASE}/letters/{draft.id}/issue")).status_code == 200
    assert (await async_client.post(f"{BASE}/letters/{draft.id}/cancel")).status_code == 409


async def test_hr_can_open_acknowledgement_scan_with_logging_and_guards(async_client, db_session, fakes):
    emp_user = uuid.uuid4()
    w1 = await _make_worker(db_session, user_id=emp_user)
    w2 = await _make_worker(db_session)
    r1, r2 = await _apply_raise(db_session, w1), await _apply_raise(db_session, w2)
    l1 = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == r1.id))).scalar_one()
    l2 = (await db_session.execute(select(HrLetter).where(HrLetter.source_id == r2.id))).scalar_one()

    assert (await async_client.post(f"{BASE}/letters/{l1.id}/issue")).status_code == 200
    assert (await async_client.post(f"{BASE}/letters/{l2.id}/issue")).status_code == 200

    # l1 gets a paper ack WITH scan; l2 gets a paper ack WITHOUT scan.
    ack1_res = await async_client.post(
        f"{BASE}/letters/{l1.id}/record-acknowledgement",
        json={"method": "paper", "scan": {"file_name": "signed.pdf", "content_base64": _b64(PDF_SAMPLE)}},
    )
    assert ack1_res.status_code == 200, ack1_res.text
    ack1_id = ack1_res.json()["acknowledgements"][0]["id"]

    ack2_res = await async_client.post(
        f"{BASE}/letters/{l2.id}/record-acknowledgement",
        json={"method": "paper"},
    )
    assert ack2_res.status_code == 200, ack2_res.text
    ack2_id = ack2_res.json()["acknowledgements"][0]["id"]

    # HR opens ack1's scan and the access is logged against target letter:<l1.id>.
    scan = await async_client.get(f"{BASE}/letters/{l1.id}/acknowledgements/{ack1_id}/file")
    assert scan.status_code == 200, scan.text
    assert scan.json()["url"].startswith("https://docs.example.test/")
    logs = (
        await db_session.execute(
            select(SensitiveAccessLog).where(
                SensitiveAccessLog.worker_id == w1.id,
                SensitiveAccessLog.target == f"letter:{l1.id}",
                SensitiveAccessLog.action == "open",
            )
        )
    ).scalars().all()
    assert len(logs) == 1

    # 404 when ack has no scan or belongs to another letter.
    assert (await async_client.get(f"{BASE}/letters/{l2.id}/acknowledgements/{ack2_id}/file")).status_code == 404
    assert (await async_client.get(f"{BASE}/letters/{l2.id}/acknowledgements/{ack1_id}/file")).status_code == 404

    # Pay rule applies on HR read.
    no_pay_hr = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="No Pay HR",
        permissions=frozenset([permissions.LETTER_READ]),
    )
    _as_actor(no_pay_hr)
    assert (await async_client.get(f"{BASE}/letters/{l1.id}/acknowledgements/{ack1_id}/file")).status_code == 404

    # Employee cannot access the HR acknowledgement scan route.
    _as_actor(Actor(user_id=emp_user, organization_id=TEST_ORG_ID, user_type="employee", name="Asha"))
    assert (await async_client.get(f"{BASE}/letters/{l1.id}/acknowledgements/{ack1_id}/file")).status_code == 403


async def test_documents_client_timeout_payload_and_error_relay():
    org_id = uuid.uuid4()
    letter_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": str(doc_id)})
        return httpx.Response(
            200,
            json={"url": "https://docs.example.test/signed", "expires_at": "2026-12-24T12:01:00Z", "file_name": "INC-2026-0001.pdf"},
        )

    async with httpx.AsyncClient(
        base_url="http://documents.test", timeout=5.0, transport=httpx.MockTransport(handler)
    ) as http:
        client = DocumentsClient(http, internal_token="tok")
        returned_id = await client.store_letter_file(
            org_id,
            letter_id,
            file_name="INC-2026-0001.pdf",
            mime_type="application/pdf",
            content=PDF_SAMPLE,
            title="Increment letter INC/2026/0001",
        )
        assert returned_id == doc_id
        await client.letter_file_link(org_id, letter_id, doc_id, uuid.uuid4())

    post_req, get_req = seen
    # Store uses a 30s timeout only on that call; download keeps the client's 5s default.
    assert post_req.extensions["timeout"]["read"] == 30.0
    assert post_req.extensions["timeout"]["connect"] == 30.0
    assert get_req.extensions["timeout"]["read"] == 5.0

    payload = json.loads(post_req.content)
    assert payload["organization_id"] == str(org_id)
    assert payload["owner_user_id"] == str(org_id)
    assert payload["subject"] == {"type": "people.letter", "id": str(letter_id)}
    assert payload["title"] == "Increment letter INC/2026/0001"
    assert payload["file_name"] == "INC-2026-0001.pdf"
    assert "Asha" not in payload["title"] and "Asha" not in payload["file_name"]
    assert "690000" not in payload["title"] and "6,90,000" not in payload["title"]

    # Coded 4xx (not 401/403) is relayed with its status, code and message.
    async def check_error(transport_handler, expected_status: int, expected_code: str, expected_msg: Optional[str] = None):
        async with httpx.AsyncClient(
            base_url="http://documents.test", timeout=5.0, transport=httpx.MockTransport(transport_handler)
        ) as http:
            client = DocumentsClient(http)
            with pytest.raises(PeopleServiceError) as exc_info:
                await client.store_letter_file(
                    org_id, letter_id, file_name="x.pdf", mime_type="application/pdf", content=PDF_SAMPLE, title="T"
                )
        assert exc_info.value.status_code == expected_status
        assert exc_info.value.detail["code"] == expected_code
        if expected_msg is not None:
            assert exc_info.value.detail["message"] == expected_msg

    await check_error(
        lambda req: httpx.Response(422, json={"code": "DISALLOWED_FILE_TYPE", "detail": "PDF is not allowed here"}),
        422,
        "DISALLOWED_FILE_TYPE",
        "PDF is not allowed here",
    )
    await check_error(
        lambda req: httpx.Response(415, json={"detail": {"code": "UNSUPPORTED_MEDIA", "message": "Bad media type"}}),
        415,
        "UNSUPPORTED_MEDIA",
        "Bad media type",
    )

    # 401, 403, 5xx, codeless 4xx, and connection errors stay DOCUMENTS_UNAVAILABLE.
    await check_error(lambda req: httpx.Response(401, json={"code": "BAD_TOKEN", "detail": "Nope"}), 503, "DOCUMENTS_UNAVAILABLE")
    await check_error(lambda req: httpx.Response(403, json={"code": "FORBIDDEN", "detail": "Nope"}), 503, "DOCUMENTS_UNAVAILABLE")
    await check_error(lambda req: httpx.Response(500, json={"code": "INTERNAL", "detail": "Boom"}), 503, "DOCUMENTS_UNAVAILABLE")
    await check_error(lambda req: httpx.Response(400, text="plain error"), 503, "DOCUMENTS_UNAVAILABLE")
    await check_error(lambda req: httpx.Response(422, json={"message": "no code"}), 503, "DOCUMENTS_UNAVAILABLE")

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    await check_error(boom, 503, "DOCUMENTS_UNAVAILABLE")


async def test_concurrent_first_template_save_returns_409(async_client, db_session, monkeypatch):
    first = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Hike 1", "body": "Dear {{employee_name}}, {{new_ctc}}."},
    )
    assert first.status_code == 200

    # Simulate another request committing the first row between find_template and flush.
    async def return_none(*args, **kwargs):
        return None

    monkeypatch.setattr(letters_service, "find_template", return_none)
    second = await async_client.put(
        f"{BASE}/letter-templates/increment",
        json={"subject": "Hike 2", "body": "Dear {{employee_name}}, {{new_ctc}}."},
    )
    assert second.status_code == 409
    assert second.json()["code"] == "TEMPLATE_CONFLICT"


async def test_unused_scope_helper_removed():
    assert not hasattr(letter_access, "_scope_covers_worker")


async def test_revenue_client_errors_and_null_letterhead():
    org_id = uuid.uuid4()

    def connect_fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with httpx.AsyncClient(base_url="http://revenue.test", transport=httpx.MockTransport(connect_fail)) as http:
        with pytest.raises(LetterheadUnavailableError) as exc_info:
            await RevenueClient(http).letterhead_images(org_id)
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["code"] == "LETTERHEAD_UNAVAILABLE"

    async with httpx.AsyncClient(
        base_url="http://revenue.test",
        transport=httpx.MockTransport(lambda req: httpx.Response(500, json={"error": "boom"})),
    ) as http:
        with pytest.raises(LetterheadUnavailableError) as exc_info:
            await RevenueClient(http).letterhead_images(org_id)
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["code"] == "LETTERHEAD_UNAVAILABLE"

    async with httpx.AsyncClient(
        base_url="http://revenue.test",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"null", headers={"content-type": "application/json"})
        ),
    ) as http:
        assert await RevenueClient(http).letterhead_images(org_id) is None


async def test_letter_times_say_they_are_utc():
    """The database gives times back without a zone; the website would read those as local time."""
    from schemas.letters import MyLetterAckResponse, MyLetterListItem

    naive = datetime(2026, 12, 24, 7, 24)
    item = MyLetterListItem(
        id=uuid.uuid4(), letter_type="increment", type_label="Increment letter", status="issued",
        subject="Salary revision", issued_at=naive, has_file=True,
    )
    ack = MyLetterAckResponse(id=uuid.uuid4(), method="in_app", acknowledged_at=naive, has_scan=False)
    assert item.model_dump(mode="json")["issued_at"] == "2026-12-24T07:24:00Z"
    assert ack.model_dump(mode="json")["acknowledged_at"] == "2026-12-24T07:24:00Z"
