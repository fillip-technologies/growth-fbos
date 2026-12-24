"""
Employee background verification tests (V1):
- Consent lifecycle (none, in-app, duplicate, stale wording, withdraw, re-consent history, paper + scan)
- Checks (all 5 types, statuses, note rules, details validation, mismatch only informs)
- Education per live entry (version bump makes open/stale, removal disappears, no-entries fallback)
- Pure overall result table
- Setting `verification_required` off/on (onboarding checklist, close_onboarding_if_complete, mismatch completes)
- Permissions, unit reach, second org, own record 404 (even superuser), employee response redaction
- Proof upload/replace (audit logs old doc id), consent scan, subject-access 404, access logs, no timeline
- Consent request neutral notice (active/no-login 409)
- Identity evidence masked only under can_see_numbers (full ID number never returned)
- Migration up/down/up on SQLite including starting from create_all tables
"""

import base64
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
from typing import Optional
import uuid

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import get_actor, get_documents_client, get_identity_client
from exceptions import DocumentsUnavailableError
from main import app
from models.credentials import WorkerEducation
from models.platform import Outbox
from models.verification import VerificationCheck, VerificationConsent
from models.worker import SensitiveAccessLog, Worker, WorkerDocument, WorkerTimelineEvent
import permissions
from services import audit_client as audit_mod, crypto, local_time, notification_client, outbox_tasks
from services.documents_client import VERIFICATION_SUBJECT, FileLink
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from services.verification_rules import (
    CONSENT_WORDING_VERSION,
    compute_overall_result,
    effective_education_type_status,
    employee_check_stage,
    verification_onboarding_status,
)
from tests.conftest import TEST_ORG_ID, FakeIdentity

BASE = "/api/people/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8088-000000999999")
UNIT_A = uuid.UUID("0191f3a2-0011-7011-8088-000000300001")
UNIT_B = uuid.UUID("0191f3a2-0011-7011-8088-000000300002")

HR_USER_ID = uuid.UUID("0191f3a2-0011-7011-8088-000000400001")
ADMIN_USER_ID = uuid.UUID("0191f3a2-0011-7011-8088-000000400002")
EMP_USER_ID = uuid.UUID("0191f3a2-0011-7011-8088-000000400003")
OTHER_USER_ID = uuid.UUID("0191f3a2-0011-7011-8088-000000400004")

PDF_BYTES = b"%PDF-1.4\n%verification-pdf\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

VER_HR = frozenset([permissions.VERIFICATION_READ, permissions.VERIFICATION_MANAGE])
HIDDEN_EMPLOYEE_WORDS = (
    "note",
    "result_note",
    "details",
    "proof",
    "checked_by",
    "checked_at",
    "mismatch",
    "could_not_verify",
    "not_needed",
    "incomplete",
    "recorded_by",
    "scan_file_name",
    "scan_document_id",
    "number_masked",
    "overall_result",
)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FakeDocuments:
    def __init__(self) -> None:
        self.down = False
        self.stored: dict[uuid.UUID, dict] = {}
        self.opened: list[tuple[str, uuid.UUID, uuid.UUID, uuid.UUID]] = []

    async def store_verification_file(
        self,
        organization_id: uuid.UUID,
        record_id: uuid.UUID,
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
            "subject_type": VERIFICATION_SUBJECT,
            "organization_id": organization_id,
            "record_id": record_id,
            "file_name": file_name,
            "mime_type": mime_type,
            "content": content,
            "title": title,
        }
        return doc_id

    async def verification_file_link(
        self,
        organization_id: uuid.UUID,
        record_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        if self.down:
            raise DocumentsUnavailableError()
        item = self.stored.get(document_id)
        if item is None or item["organization_id"] != organization_id or item["record_id"] != record_id:
            return None
        self.opened.append((VERIFICATION_SUBJECT, organization_id, record_id, for_user_id))
        return FileLink(
            url=f"https://docs.test/verification/{document_id}",
            expires_at="2026-12-24T13:01:00Z",
            file_name=item["file_name"],
        )


def _set_actor(
    user_id: uuid.UUID,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    perms: frozenset[str] = frozenset(),
    unit_scopes: Optional[dict[str, frozenset[uuid.UUID]]] = None,
    is_superuser: bool = False,
    name: str = "User",
) -> None:
    actor = Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type="client_admin" if is_superuser else "employee",
        name=name,
        is_superuser=is_superuser,
        permissions=perms,
        unit_scopes=unit_scopes or {},
    )

    async def _override() -> Actor:
        return actor

    app.dependency_overrides[get_actor] = _override


@pytest.fixture
def fakes(monkeypatch):
    docs = FakeDocuments()
    notices: list[dict] = []
    audits: list[dict] = []

    def _capture_notice(organization_id, user_ids=(), **kwargs):
        notices.append({"organization_id": organization_id, "user_ids": list(user_ids), **kwargs})

    def _capture_audit(organization_id, **kwargs):
        audits.append({"organization_id": organization_id, **kwargs})

    async def _fake_zone(_identity, _org_id):
        from zoneinfo import ZoneInfo
        return ZoneInfo("UTC")

    monkeypatch.setattr(notification_client.notification_client, "notify", _capture_notice)
    monkeypatch.setattr(audit_mod.audit_client, "record", _capture_audit)
    monkeypatch.setattr(local_time, "organization_zone", _fake_zone)
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", "test-secret-key-for-verification-1234567890")
    app.dependency_overrides[get_documents_client] = lambda: docs
    app.dependency_overrides[get_identity_client] = FakeIdentity
    yield {"docs": docs, "notices": notices, "audits": audits}
    app.dependency_overrides.pop(get_documents_client, None)
    app.dependency_overrides.pop(get_identity_client, None)
    app.dependency_overrides.pop(get_actor, None)


async def _make_worker(
    db_session: AsyncSession,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_id: Optional[uuid.UUID] = None,
    unit_id: Optional[uuid.UUID] = UNIT_A,
    first_name: str = "Asha",
    last_name: str = "Rao",
) -> Worker:
    worker = Worker(
        id=uuid.uuid4(),
        organization_id=org_id,
        user_id=user_id,
        unit_id=unit_id,
        worker_code=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        first_name=first_name,
        last_name=last_name,
        work_email=f"{uuid.uuid4().hex[:8]}@company.com",
        designation="Engineer",
        status="active",
        date_of_joining=date(2026, 12, 1),
    )
    db_session.add(worker)
    await db_session.flush()
    return worker


async def _make_education(
    db_session: AsyncSession,
    worker: Worker,
    *,
    level: str = "graduation",
    degree: str = "BTech",
    institution: str = "IIT",
    version: int = 1,
    created_by: uuid.UUID = EMP_USER_ID,
) -> WorkerEducation:
    entry = WorkerEducation(
        id=uuid.uuid4(),
        organization_id=worker.organization_id,
        worker_id=worker.id,
        level=level,
        degree=degree,
        institution=institution,
        status="to_verify",
        version=version,
        created_by=created_by,
    )
    db_session.add(entry)
    await db_session.flush()
    return entry


def _assert_no_hidden_fields(payload: dict) -> None:
    text = str(payload)
    for key in HIDDEN_EMPLOYEE_WORDS:
        assert f"'{key}'" not in text, f"Hidden field '{key}' leaked in employee response: {payload}"


async def _finish_all_five(async_client, worker_id: uuid.UUID, *, address_status: str = "verified", edu_id: Optional[str] = None):
    for ctype in ("identity", "employment", "reference"):
        r = await async_client.put(
            f"{BASE}/workers/{worker_id}/verification/checks/{ctype}",
            json={"status": "verified"},
        )
        assert r.status_code == 200, r.text
    addr_body = {"status": address_status}
    if address_status in ("mismatch", "could_not_verify", "not_needed"):
        addr_body["note"] = f"Note for {address_status}"
    r = await async_client.put(
        f"{BASE}/workers/{worker_id}/verification/checks/address",
        json=addr_body,
    )
    assert r.status_code == 200, r.text
    edu_body = {"status": "verified" if edu_id else "not_needed"}
    if edu_id:
        edu_body["education_entry_id"] = edu_id
    else:
        edu_body["note"] = "No education entries"
    r = await async_client.put(
        f"{BASE}/workers/{worker_id}/verification/checks/education",
        json=edu_body,
    )
    assert r.status_code == 200, r.text
    return r.json()


# --- Pure rules -------------------------------------------------------------------------------


def test_overall_result_table():
    open_all = {ct: "open" for ct in ("identity", "address", "education", "employment", "reference")}
    assert compute_overall_result(open_all, False) == "consent_needed"
    assert compute_overall_result(open_all, True) == "in_progress"

    partial = {**open_all, "identity": "verified"}
    assert compute_overall_result(partial, False) == "consent_needed"
    assert compute_overall_result(partial, True) == "in_progress"

    all_verified = {ct: "verified" for ct in open_all}
    assert compute_overall_result(all_verified, True) == "verified"
    assert compute_overall_result(all_verified, False) == "verified"

    with_not_needed = {**all_verified, "employment": "not_needed"}
    assert compute_overall_result(with_not_needed, True) == "verified"

    all_not_needed = {ct: "not_needed" for ct in open_all}
    assert compute_overall_result(all_not_needed, True) == "verified"

    with_cnv = {**all_verified, "reference": "could_not_verify"}
    assert compute_overall_result(with_cnv, True) == "incomplete"
    assert compute_overall_result(with_cnv, False) == "incomplete"

    with_mismatch = {**with_cnv, "address": "mismatch"}
    assert compute_overall_result(with_mismatch, True) == "mismatch"
    assert compute_overall_result(with_mismatch, False) == "mismatch"

    assert verification_onboarding_status(open_all, False) == "pending"
    assert verification_onboarding_status(open_all, True) == "uploaded"
    assert verification_onboarding_status(with_mismatch, True) == "verified"
    assert verification_onboarding_status(with_cnv, False) == "verified"

    assert employee_check_stage("open", False) == "waiting"
    assert employee_check_stage("open", True) == "in_progress"
    assert employee_check_stage("mismatch", False) == "finished"
    assert employee_check_stage("verified", True) == "finished"

    assert effective_education_type_status([], None) == "open"
    assert effective_education_type_status([], "not_needed") == "not_needed"
    assert effective_education_type_status([], "could_not_verify") == "could_not_verify"
    assert effective_education_type_status([], "verified") == "open"
    assert effective_education_type_status(["verified", "open"], None) == "open"
    assert effective_education_type_status(["verified", "mismatch"], None) == "mismatch"
    assert effective_education_type_status(["verified", "could_not_verify"], None) == "could_not_verify"
    assert effective_education_type_status(["verified", "not_needed"], None) == "verified"
    assert effective_education_type_status(["not_needed", "not_needed"], None) == "not_needed"


# --- Consent & checks lifecycle ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_consent_lifecycle_and_no_recording_without_consent(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)

    # No consent yet: employee sees waiting, HR sees consent_needed.
    _set_actor(EMP_USER_ID)
    me = (await async_client.get(f"{BASE}/workers/me/verification")).json()
    _assert_no_hidden_fields(me)
    assert me["consent"]["active"] is False
    assert me["consent"]["wording_version"] == CONSENT_WORDING_VERSION
    assert me["finished"] is False
    assert all(c["status"] == "waiting" for c in me["checks"])

    _set_actor(HR_USER_ID, perms=VER_HR)
    hr = (await async_client.get(f"{BASE}/workers/{worker.id}/verification")).json()
    assert hr["overall_result"] == "consent_needed"
    assert hr["active_consent"] is None

    # Cannot record check or proof without consent.
    refused = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/identity",
        json={"status": "verified"},
    )
    assert refused.status_code == 409 and refused.json()["code"] == "VERIFICATION_CONSENT_REQUIRED"

    refused_proof = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/checks/identity/proof",
        json={"file_name": "id.pdf", "content_base64": _b64(PDF_BYTES)},
    )
    assert refused_proof.status_code == 409 and refused_proof.json()["code"] == "VERIFICATION_CONSENT_REQUIRED"

    # Stale wording is rejected.
    _set_actor(EMP_USER_ID)
    stale = await async_client.post(
        f"{BASE}/workers/me/verification/consent",
        json={"wording_version": "old-v0"},
    )
    assert stale.status_code == 409 and stale.json()["code"] == "STALE_CONSENT_WORDING"

    # Employee gives consent twice -> single active row.
    c1 = await async_client.post(
        f"{BASE}/workers/me/verification/consent",
        json={"wording_version": CONSENT_WORDING_VERSION},
    )
    assert c1.status_code == 200 and c1.json()["consent"]["active"] is True
    assert all(c["status"] == "in_progress" for c in c1.json()["checks"])

    c2 = await async_client.post(
        f"{BASE}/workers/me/verification/consent",
        json={"wording_version": CONSENT_WORDING_VERSION},
    )
    assert c2.status_code == 200 and c2.json()["consent"]["active"] is True
    rows = (await db_session.execute(
        select(VerificationConsent).where(VerificationConsent.worker_id == worker.id)
    )).scalars().all()
    assert len(rows) == 1

    # HR records identity check.
    _set_actor(HR_USER_ID, perms=VER_HR)
    r = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/identity",
        json={"status": "verified", "note": "PAN matched"},
    )
    assert r.status_code == 200
    assert r.json()["overall_result"] == "in_progress"

    # Employee withdraws -> cannot record further, existing result stays readable by HR.
    _set_actor(EMP_USER_ID)
    w = await async_client.delete(f"{BASE}/workers/me/verification/consent")
    assert w.status_code == 200 and w.json()["consent"]["active"] is False
    _assert_no_hidden_fields(w.json())
    stages = {c["check_type"]: c["status"] for c in w.json()["checks"]}
    assert stages["identity"] == "finished"
    assert stages["address"] == "waiting"

    _set_actor(HR_USER_ID, perms=VER_HR)
    blocked = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/address",
        json={"status": "verified"},
    )
    assert blocked.status_code == 409 and blocked.json()["code"] == "VERIFICATION_CONSENT_REQUIRED"

    hr_after = (await async_client.get(f"{BASE}/workers/{worker.id}/verification")).json()
    id_check = next(c for c in hr_after["checks"] if c["check_type"] == "identity")
    assert id_check["status"] == "verified" and id_check["result_note"] == "PAN matched"

    # Re-consenting after withdrawal creates a NEW row; history is kept.
    _set_actor(EMP_USER_ID)
    re = await async_client.post(
        f"{BASE}/workers/me/verification/consent",
        json={"wording_version": CONSENT_WORDING_VERSION},
    )
    assert re.status_code == 200 and re.json()["consent"]["active"] is True
    all_consents = (await db_session.execute(
        select(VerificationConsent).where(VerificationConsent.worker_id == worker.id)
    )).scalars().all()
    assert len(all_consents) == 2
    assert sum(1 for c in all_consents if c.withdrawn_at is None) == 1
    assert sum(1 for c in all_consents if c.withdrawn_at is not None) == 1

    # Nothing written to employee timeline.
    timeline = (await db_session.execute(
        select(WorkerTimelineEvent).where(WorkerTimelineEvent.worker_id == worker.id)
    )).scalars().all()
    assert timeline == []


@pytest.mark.asyncio
async def test_paper_consent_scan_and_history(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=None)
    _set_actor(HR_USER_ID, perms=VER_HR)

    # Future date rejected.
    future = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    bad_date = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={"given_on": future},
    )
    assert bad_date.status_code == 422

    # Stale wording rejected.
    stale = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={"wording_version": "old-v0"},
    )
    assert stale.status_code == 409 and stale.json()["code"] == "STALE_CONSENT_WORDING"

    # Paper consent with scan succeeds and can be opened (logged).
    r = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={
            "given_on": datetime.now(timezone.utc).date().isoformat(),
            "note": "Signed copy filed",
            "scan": {"file_name": "consent.pdf", "content_base64": _b64(PDF_BYTES)},
        },
    )
    assert r.status_code == 200, r.text
    ac = r.json()["active_consent"]
    assert ac["method"] == "paper" and ac["has_scan"] is True and ac["note"] == "Signed copy filed"

    # Calling paper consent again returns the existing active consent without a duplicate row.
    r2 = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={"note": "Second copy"},
    )
    assert r2.status_code == 200 and r2.json()["active_consent"]["id"] == ac["id"]

    # Open scan -> signed link + SensitiveAccessLog entry.
    link = await async_client.get(f"{BASE}/workers/{worker.id}/verification/consent/file")
    assert link.status_code == 200 and "url" in link.json()
    logs = (await db_session.execute(
        select(SensitiveAccessLog).where(
            SensitiveAccessLog.worker_id == worker.id,
            SensitiveAccessLog.action == "open",
        )
    )).scalars().all()
    assert len(logs) == 1


@pytest.mark.asyncio
async def test_paper_consent_refuses_date_before_latest_withdrawal(async_client, db_session, fakes, monkeypatch):
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")

    async def _fake_ist(_identity, _org_id):
        return ist

    monkeypatch.setattr(local_time, "organization_zone", _fake_ist)

    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    # Withdrawal at 2026-12-20T19:30:00Z is 2026-12-21 01:00 in Asia/Kolkata.
    db_session.add(
        VerificationConsent(
            id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            worker_id=worker.id,
            wording_version=CONSENT_WORDING_VERSION,
            method="in_app",
            given_at=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
            recorded_by=EMP_USER_ID,
            withdrawn_at=datetime(2026, 12, 20, 19, 30, tzinfo=timezone.utc),
            withdrawn_by=EMP_USER_ID,
        )
    )
    await db_session.flush()

    _set_actor(HR_USER_ID, perms=VER_HR)

    # 2026-12-20 is the same UTC day, but BEFORE the withdrawal date (2026-12-21) in Asia/Kolkata.
    old_form = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={"given_on": "2026-12-20", "note": "Old signed form"},
    )
    assert old_form.status_code == 422, old_form.text
    err_body = old_form.json()
    assert err_body["code"] == "VALIDATION_ERROR"
    assert any(d.get("field") == "given_on" for d in err_body.get("errors", []))

    # Same day as withdrawal in the company's time zone (2026-12-21) is allowed.
    same_day = await async_client.post(
        f"{BASE}/workers/{worker.id}/verification/consent",
        json={"given_on": "2026-12-21", "note": "Fresh form signed same day"},
    )
    assert same_day.status_code == 200, same_day.text
    assert same_day.json()["active_consent"]["method"] == "paper"


# --- Statuses, notes, and details validation --------------------------------------------------


@pytest.mark.asyncio
async def test_statuses_notes_and_details_validation(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    _set_actor(EMP_USER_ID)
    await async_client.post(f"{BASE}/workers/me/verification/consent", json={"wording_version": CONSENT_WORDING_VERSION})
    _set_actor(HR_USER_ID, perms=VER_HR)

    # mismatch, could_not_verify, not_needed require note.
    for status in ("mismatch", "could_not_verify", "not_needed"):
        res = await async_client.put(
            f"{BASE}/workers/{worker.id}/verification/checks/address",
            json={"status": status},
        )
        assert res.status_code == 422, status
        res_blank = await async_client.put(
            f"{BASE}/workers/{worker.id}/verification/checks/address",
            json={"status": status, "note": "   "},
        )
        assert res_blank.status_code == 422, status
        ok = await async_client.put(
            f"{BASE}/workers/{worker.id}/verification/checks/address",
            json={"status": status, "note": f"Reason for {status}"},
        )
        assert ok.status_code == 200, ok.text

    # Mismatch never alters employee status.
    await db_session.refresh(worker)
    assert worker.status == "active"

    # open and verified need no note.
    for status in ("open", "verified"):
        ok = await async_client.put(
            f"{BASE}/workers/{worker.id}/verification/checks/identity",
            json={"status": status},
        )
        assert ok.status_code == 200, ok.text

    # Details validation: identity & education reject details.
    for ctype in ("identity", "education"):
        bad = await async_client.put(
            f"{BASE}/workers/{worker.id}/verification/checks/{ctype}",
            json={"status": "verified", "details": {"extra": "no"}},
        )
        assert bad.status_code == 422

    # Valid details for address, employment, reference.
    addr = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/address",
        json={"status": "verified", "details": {"address": "12 MG Road", "period": "2022-2026"}},
    )
    assert addr.status_code == 200
    emp = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/employment",
        json={
            "status": "verified",
            "details": {"company": "Acme", "designation": "Dev", "from": "2020-01", "to": "2022-12", "contact": "hr@acme.test"},
        },
    )
    assert emp.status_code == 200
    ref = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/reference",
        json={"status": "verified", "details": {"name": "Priya", "relation": "Manager", "contact": "priya@acme.test"}},
    )
    assert ref.status_code == 200

    # Unknown detail field rejected.
    bad_key = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/reference",
        json={"status": "verified", "details": {"salary": "100"}},
    )
    assert bad_key.status_code == 422

    # Non-string detail value rejected.
    bad_type = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/address",
        json={"status": "verified", "details": {"period": 2024}},
    )
    assert bad_type.status_code == 422

    # education_entry_id refused on non-education check types.
    bad_edu_id = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/identity",
        json={"status": "verified", "education_entry_id": str(uuid.uuid4())},
    )
    assert bad_edu_id.status_code == 422


# --- Education per entry, version change, removed entry, no entries ---------------------------


@pytest.mark.asyncio
async def test_education_per_entry_version_removal_and_no_entries(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    _set_actor(EMP_USER_ID)
    await async_client.post(f"{BASE}/workers/me/verification/consent", json={"wording_version": CONSENT_WORDING_VERSION})
    _set_actor(HR_USER_ID, perms=VER_HR)

    # No entries: verified/mismatch refused; not_needed allowed.
    bad = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/education",
        json={"status": "verified"},
    )
    assert bad.status_code == 422
    gen = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/education",
        json={"status": "not_needed", "note": "No formal degree"},
    )
    assert gen.status_code == 200
    assert next(c for c in gen.json()["checks"] if c["check_type"] == "education")["status"] == "not_needed"

    # Once a live education entry exists, the general result stops counting and entry id is required.
    e1 = await _make_education(db_session, worker, level="class_12", degree="", institution="DPS")
    e2 = await _make_education(db_session, worker, level="graduation", degree="BTech", institution="IIT")
    hr = (await async_client.get(f"{BASE}/workers/{worker.id}/verification")).json()
    assert next(c for c in hr["checks"] if c["check_type"] == "education")["status"] == "open"
    assert len(hr["education_checks"]) == 2

    missing_id = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/education",
        json={"status": "verified"},
    )
    assert missing_id.status_code == 422

    # Check both entries.
    assert (await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/education",
        json={"status": "verified", "education_entry_id": str(e1.id)},
    )).status_code == 200
    r2 = await async_client.put(
        f"{BASE}/workers/{worker.id}/verification/checks/education",
        json={"status": "verified", "education_entry_id": str(e2.id)},
    )
    assert r2.status_code == 200
    assert next(c for c in r2.json()["checks"] if c["check_type"] == "education")["status"] == "verified"

    # Version change on e2 makes it stale and open again.
    e2.version = 2
    await db_session.flush()
    hr_stale = (await async_client.get(f"{BASE}/workers/{worker.id}/verification")).json()
    assert next(c for c in hr_stale["checks"] if c["check_type"] == "education")["status"] == "open"
    e2_row = next(c for c in hr_stale["education_checks"] if c["education_entry_id"] == str(e2.id))
    assert e2_row["status"] == "open" and e2_row["stale"] is True

    # Removing e2 makes it disappear; e1 alone is verified so education is verified again.
    e2.removed_at = datetime.now(timezone.utc)
    await db_session.flush()
    hr_removed = (await async_client.get(f"{BASE}/workers/{worker.id}/verification")).json()
    assert len(hr_removed["education_checks"]) == 1
    assert next(c for c in hr_removed["checks"] if c["check_type"] == "education")["status"] == "verified"


# --- Setting verification_required & onboarding checklist (D7) --------------------------------


@pytest.mark.asyncio
async def test_verification_required_setting_and_onboarding_checklist(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    _set_actor(ADMIN_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)

    # Default is off; checklist unchanged; "verification" not tickable in ALL_ITEMS.
    assert (await async_client.get(f"{BASE}/job-description-settings")).json()["verification_required"] is False
    bad_req = await async_client.put(f"{BASE}/onboarding/requirements", json={"required": ["verification"]})
    assert bad_req.status_code == 422

    # Require only address_proof and verify it so onboarding is complete while setting is off.
    assert (await async_client.put(f"{BASE}/onboarding/requirements", json={"required": ["address_proof"]})).status_code == 200
    db_session.add(WorkerDocument(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=worker.id,
        document_type="address_proof",
        document_id=uuid.uuid4(),
        status="verified",
        verified=True,
    ))
    await db_session.flush()

    ob_off = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    assert not any(i["code"] == "verification" for i in ob_off["items"])
    assert ob_off["complete"] is True

    # Turn verification_required ON: blocks onboarding as pending.
    upd = await async_client.patch(f"{BASE}/job-description-settings", json={"verification_required": True})
    assert upd.status_code == 200 and upd.json()["verification_required"] is True

    ob_pending = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    ver_item = next(i for i in ob_pending["items"] if i["code"] == "verification")
    assert ver_item["kind"] == "verification" and ver_item["required"] is True and ver_item["status"] == "pending"
    assert ob_pending["complete"] is False
    assert await outbox_tasks.close_onboarding_if_complete(db_session, TEST_ORG_ID, worker.id) is False

    # Employee gives consent -> onboarding item moves to uploaded.
    _set_actor(EMP_USER_ID)
    await async_client.post(f"{BASE}/workers/me/verification/consent", json={"wording_version": CONSENT_WORDING_VERSION})
    _set_actor(HR_USER_ID, perms=VER_HR | frozenset([permissions.EMPLOYEE_READ]))
    ob_up = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    assert next(i for i in ob_up["items"] if i["code"] == "verification")["status"] == "uploaded"
    assert ob_up["complete"] is False

    # Finish all 5 checks WITH a mismatch -> completes onboarding and queues close outbox event!
    hr_done = await _finish_all_five(async_client, worker.id, address_status="mismatch")
    assert hr_done["overall_result"] == "mismatch"

    ob_done = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    assert next(i for i in ob_done["items"] if i["code"] == "verification")["status"] == "verified"
    assert ob_done["complete"] is True
    closes = (await db_session.execute(
        select(Outbox).where(Outbox.event_type == outbox_tasks.CLOSE_EVENT, Outbox.aggregate_id == worker.id)
    )).scalars().all()
    assert len(closes) == 1

    # Queue onboarding checklist includes verification item when setting is on.
    outbox_row = await outbox_tasks.queue_onboarding_checklist(db_session, TEST_ORG_ID, worker)
    assert outbox_row is not None
    assert any("verification" in item["text"].lower() for item in outbox_row.payload["checklist"])


# --- Access control, own record, files, consent request, masked IDs ---------------------------


@pytest.mark.asyncio
async def test_access_control_own_record_files_and_masked_ids(async_client, db_session, fakes):
    worker_a = await _make_worker(db_session, user_id=EMP_USER_ID, unit_id=UNIT_A)
    worker_b = await _make_worker(db_session, user_id=OTHER_USER_ID, unit_id=UNIT_B)
    worker_other_org = await _make_worker(db_session, org_id=OTHER_ORG_ID, unit_id=UNIT_A)

    # Store encrypted PAN and Aadhaar for worker_a.
    full_pan = "ABCDE1234F"
    db_session.add(WorkerDocument(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=worker_a.id,
        document_type="pan",
        number_encrypted=crypto.encrypt(full_pan),
        number_last4=crypto.last4(full_pan),
        status="verified",
        verified=True,
        verified_at=datetime.now(timezone.utc),
    ))
    await db_session.flush()

    # Plain member gets 403 on HR routes.
    _set_actor(OTHER_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification")).status_code == 403
    assert (await async_client.put(f"{BASE}/workers/{worker_a.id}/verification/checks/identity", json={"status": "verified"})).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof")).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification/consent/file")).status_code == 403
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/consent-requests")).status_code == 403

    # Unit-limited HR (UNIT_A only) reaches worker_a but gets 404 on worker_b and other org.
    _set_actor(
        HR_USER_ID,
        perms=VER_HR,
        unit_scopes={
            permissions.VERIFICATION_READ: frozenset([UNIT_A]),
            permissions.VERIFICATION_MANAGE: frozenset([UNIT_A]),
        },
    )
    hr_a = await async_client.get(f"{BASE}/workers/{worker_a.id}/verification")
    assert hr_a.status_code == 200
    assert full_pan not in hr_a.text
    # Without employee.manage or compensation.read, number_masked is None.
    assert hr_a.json()["identity_evidence"][0]["number_masked"] is None
    assert (await async_client.get(f"{BASE}/workers/{worker_b.id}/verification")).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/{worker_other_org.id}/verification")).status_code == 404

    # With employee.manage, masked number is shown, NEVER full number.
    _set_actor(HR_USER_ID, perms=VER_HR | frozenset([permissions.EMPLOYEE_MANAGE]))
    hr_masked = await async_client.get(f"{BASE}/workers/{worker_a.id}/verification")
    assert hr_masked.status_code == 200
    assert full_pan not in hr_masked.text
    assert hr_masked.json()["identity_evidence"][0]["number_masked"] == crypto.mask(crypto.last4(full_pan))

    # Own record on HR routes returns 404 even for superusers/admins!
    _set_actor(EMP_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification")).status_code == 404
    assert (await async_client.put(f"{BASE}/workers/{worker_a.id}/verification/checks/identity", json={"status": "verified"})).status_code == 404
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof", json={"file_name": "p.pdf", "content_base64": _b64(PDF_BYTES)})).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof")).status_code == 404
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/consent", json={})).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/verification/consent/file")).status_code == 404
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/consent-requests")).status_code == 404

    # Consent request sends neutral notice; 409 for active consent or no login.
    _set_actor(HR_USER_ID, perms=VER_HR)
    no_login = await _make_worker(db_session, user_id=None, unit_id=UNIT_A)
    nl_res = await async_client.post(f"{BASE}/workers/{no_login.id}/verification/consent-requests")
    assert nl_res.status_code == 409 and nl_res.json()["code"] == "NO_LOGIN"

    req = await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/consent-requests")
    assert req.status_code == 200 and req.json() == {"sent": True}
    assert len(fakes["notices"]) == 1
    notice = fakes["notices"][0]
    assert notice["event_type"] == "people.verification.consent_requested.v1"
    assert notice["action_url"] == "/people/my-verification"
    assert "mismatch" not in notice["body"].lower() and "verified" not in notice["body"].lower()

    # Employee consents -> consent request now 409 CONSENT_ALREADY_ACTIVE.
    _set_actor(EMP_USER_ID)
    await async_client.post(f"{BASE}/workers/me/verification/consent", json={"wording_version": CONSENT_WORDING_VERSION})
    _set_actor(HR_USER_ID, perms=VER_HR)
    dup_req = await async_client.post(f"{BASE}/workers/{worker_a.id}/verification/consent-requests")
    assert dup_req.status_code == 409 and dup_req.json()["code"] == "CONSENT_ALREADY_ACTIVE"

    # Proof upload and replace logs old proof_document_id in audit log.
    p1 = await async_client.post(
        f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof",
        json={"file_name": "proof1.pdf", "content_base64": _b64(PDF_BYTES)},
    )
    assert p1.status_code == 200
    assert len(fakes["docs"].stored) == 1
    first_doc_id = next(iter(fakes["docs"].stored))

    p2 = await async_client.post(
        f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof",
        json={"file_name": "proof2.png", "content_base64": _b64(PNG_BYTES)},
    )
    assert p2.status_code == 200
    assert len(fakes["docs"].stored) == 2
    assert any(
        any(field == "proof_document_id" and str(old) == str(first_doc_id) for field, old, _new in a.get("changes", ()))
        for a in fakes["audits"]
    )

    # Opening proof works for HR with read, fails for other unit/member/own record.
    opened = await async_client.get(f"{BASE}/workers/{worker_a.id}/verification/checks/identity/proof")
    assert opened.status_code == 200

    # people.verification stays unknown to /internal/subject-access.
    _set_actor(ADMIN_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)
    sa = await async_client.get(f"{BASE}/internal/subject-access/people.verification/{worker_a.id}")
    assert sa.status_code == 404


# --- Migration up / down / up on SQLite -------------------------------------------------------


def _run_alembic(service_dir: Path, db_url: str, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": db_url}
    res = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=service_dir,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"alembic {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}"


def test_migration_up_down_up_and_existing_tables(tmp_path):
    from sqlalchemy import text
    from database.base import Base

    service_dir = Path(__file__).resolve().parents[1]

    # Case 1: DB at revision o0c1d2e3f4a7 (without verification tables/column) -> upgrade -> downgrade -> upgrade
    # (The earliest legacy migration uses ALTER CONSTRAINT which SQLite lacks, so start from create_all minus V1.)
    db_path = tmp_path / "verify_mig.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"
    engine = create_engine(sync_url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE verification_checks"))
        conn.execute(text("DROP TABLE verification_consents"))
    engine.dispose()
    _run_alembic(service_dir, async_url, "stamp", "o0c1d2e3f4a7")

    # Drop verification_required column so upgrade actually exercises add_column.
    engine = create_engine(sync_url)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE people_settings DROP COLUMN verification_required"))
    insp = inspect(engine)
    assert "verification_consents" not in set(insp.get_table_names())
    assert "verification_checks" not in set(insp.get_table_names())
    assert "verification_required" not in {c["name"] for c in insp.get_columns("people_settings")}
    engine.dispose()

    _run_alembic(service_dir, async_url, "upgrade", "head")
    engine = create_engine(sync_url)
    insp = inspect(engine)
    assert {"verification_consents", "verification_checks"} <= set(insp.get_table_names())
    assert "verification_required" in {c["name"] for c in insp.get_columns("people_settings")}
    engine.dispose()

    _run_alembic(service_dir, async_url, "downgrade", "o0c1d2e3f4a7")
    engine = create_engine(sync_url)
    insp = inspect(engine)
    assert "verification_consents" not in set(insp.get_table_names())
    assert "verification_checks" not in set(insp.get_table_names())
    assert "verification_required" not in {c["name"] for c in insp.get_columns("people_settings")}
    engine.dispose()

    _run_alembic(service_dir, async_url, "upgrade", "head")
    engine = create_engine(sync_url)
    insp = inspect(engine)
    assert {"verification_consents", "verification_checks"} <= set(insp.get_table_names())
    assert "verification_required" in {c["name"] for c in insp.get_columns("people_settings")}
    engine.dispose()

    # Case 2: tables/column already created by create_all before migration runs
    db_path_2 = tmp_path / "verify_create_all.db"
    async_url_2 = f"sqlite+aiosqlite:///{db_path_2}"
    sync_url_2 = f"sqlite:///{db_path_2}"
    engine2 = create_engine(sync_url_2)
    Base.metadata.create_all(engine2)
    engine2.dispose()

    _run_alembic(service_dir, async_url_2, "stamp", "o0c1d2e3f4a7")
    _run_alembic(service_dir, async_url_2, "upgrade", "head")
    engine2 = create_engine(sync_url_2)
    insp2 = inspect(engine2)
    assert {"verification_consents", "verification_checks"} <= set(insp2.get_table_names())
    assert "verification_required" in {c["name"] for c in insp2.get_columns("people_settings")}
    engine2.dispose()
