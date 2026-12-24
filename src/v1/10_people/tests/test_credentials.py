"""
Education, certificates, and additional documents tests (E1, E2): five levels with multiple files,
validation rules, permission isolation, unit reach and second org, hr_only secrecy (including HR
on own record and superuser), self-verification refusal, stale versions, verified->changed->to_verify,
removed files in history and blocked from employees, limits, content-based file detection,
onboarding integration (old/new/both/neither + close_onboarding_if_complete), training certificates,
earlier upload link, storage failure rollback, subject-access 404, notices, and per-request commits.
"""

import base64
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Optional
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from database.session import get_db
from dependencies import get_actor, get_documents_client, get_identity_client
from exceptions import DocumentsUnavailableError
from main import app
from models.credentials import WorkerCertificate, WorkerCredentialFile, WorkerEducation, WorkerExtraDocument
from models.platform import Outbox
from models.training import TrainingCourse, TrainingEnrollment, TrainingSession
from models.worker import SensitiveAccessLog, Worker, WorkerDocument
import permissions
from services import local_time, notification_client, outbox_tasks
from services.documents_client import CREDENTIAL_SUBJECT, DocumentsClient, FileLink
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from tests.conftest import TEST_ORG_ID, FakeIdentity

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")
UNIT_A = uuid.UUID("0191f3a2-0011-7011-8077-000000300001")
UNIT_B = uuid.UUID("0191f3a2-0011-7011-8077-000000300002")

HR_USER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000400001")
VERIFIER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000400002")
EMP_USER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000400003")
SECOND_USER_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000400004")

PDF_BYTES = b"%PDF-1.4\n%test-pdf\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF"

ALL_FILE_HR = frozenset([
    permissions.EMPLOYEE_FILE_READ,
    permissions.EMPLOYEE_FILE_MANAGE,
    permissions.EMPLOYEE_FILE_VERIFY,
])


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FakeDocuments:
    def __init__(self) -> None:
        self.down = False
        self.stored: dict[uuid.UUID, dict] = {}
        self.opened: list[tuple[str, uuid.UUID, uuid.UUID, uuid.UUID]] = []

    async def store_credential_file(
        self,
        organization_id: uuid.UUID,
        entry_id: uuid.UUID,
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
            "subject_type": CREDENTIAL_SUBJECT,
            "organization_id": organization_id,
            "entry_id": entry_id,
            "file_name": file_name,
            "mime_type": mime_type,
            "content": content,
            "title": title,
        }
        return doc_id

    async def credential_file_link(
        self,
        organization_id: uuid.UUID,
        entry_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        if self.down:
            raise DocumentsUnavailableError()
        item = self.stored.get(document_id)
        if item is None or item["organization_id"] != organization_id or item["entry_id"] != entry_id:
            return None
        self.opened.append((CREDENTIAL_SUBJECT, organization_id, entry_id, for_user_id))
        return FileLink(
            url=f"https://docs.test/cred/{document_id}",
            expires_at="2026-12-24T12:01:00Z",
            file_name=item["file_name"],
        )

    async def employee_file_link(
        self,
        organization_id: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        if self.down:
            raise DocumentsUnavailableError()
        self.opened.append(("people.employee", organization_id, worker_id, for_user_id))
        return FileLink(
            url=f"https://docs.test/emp/{document_id}",
            expires_at="2026-12-24T12:01:00Z",
            file_name="legacy_degree.pdf",
        )


@pytest.fixture
def fakes(monkeypatch):
    docs = FakeDocuments()
    notices: list[dict] = []

    def capture_notify(organization_id, user_ids, **kwargs):
        notices.append({"organization_id": organization_id, "user_ids": user_ids, **kwargs})

    monkeypatch.setattr(notification_client.notification_client, "notify", capture_notify)
    local_time.clear_cache()
    app.dependency_overrides[get_documents_client] = lambda: docs
    try:
        yield {"docs": docs, "notices": notices}
    finally:
        app.dependency_overrides.pop(get_documents_client, None)
        local_time.clear_cache()


def as_actor(
    user_id: uuid.UUID,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    perms: frozenset[str] = frozenset(),
    unit_scopes: Optional[dict[str, frozenset[uuid.UUID]]] = None,
    is_superuser: bool = False,
    name: str = "Tester",
) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type="employee",
        name=name,
        is_superuser=is_superuser,
        permissions=perms,
        unit_scopes=unit_scopes or {},
    )


async def _make_worker(
    db_session: AsyncSession,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_id: Optional[uuid.UUID] = EMP_USER_ID,
    unit_id: Optional[uuid.UUID] = UNIT_A,
    first_name: str = "Riya",
    last_name: str = "Sharma",
) -> Worker:
    worker = Worker(
        id=uuid.uuid4(),
        organization_id=org_id,
        user_id=user_id,
        unit_id=unit_id,
        first_name=first_name,
        last_name=last_name,
        work_email=f"{uuid.uuid4().hex[:8]}@company.com",
        designation="Engineer",
        date_of_joining=date(2024, 1, 1),
    )
    db_session.add(worker)
    await db_session.flush()
    return worker


async def _upload(client, path: str, label: str = "marksheet", name: str = "doc.pdf", data: bytes = PDF_BYTES):
    return await client.post(path, json={"label": label, "file_name": name, "content_base64": _b64(data)})


async def test_five_education_levels_with_multiple_files_and_ordering(async_client, db_session, fakes):
    worker = await _make_worker(db_session)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))

    payloads = [
        {"level": "class_10", "institution": "DPS", "board": "CBSE", "end_year": 2014, "marks_type": "percent", "marks_value": 92.5},
        {"level": "class_12", "institution": "DPS", "board": "CBSE", "stream": "Science", "end_year": 2016, "marks_type": "percent", "marks_value": 89},
        {"level": "graduation", "institution": "IIT", "degree": "B.Tech", "specialisation": "CS", "start_year": 2016, "end_year": 2020, "marks_type": "cgpa", "marks_value": 8.4},
        {"level": "post_graduation", "institution": "IISc", "degree": "M.Tech", "specialisation": "AI", "start_year": 2020, "end_year": 2022, "marks_type": "cgpa", "marks_value": 3.8, "marks_out_of": 4},
        {"level": "phd", "institution": "IISc", "degree": "PhD", "start_year": 2022, "still_studying": True},
    ]
    created_ids = []
    for p in payloads:
        res = await async_client.post(f"{BASE}/workers/me/education", json=p)
        assert res.status_code == 201, res.text
        entry = res.json()
        assert "added_by" not in entry and "checked_by" not in entry
        assert entry["created_by_self"] is True
        created_ids.append(entry["id"])

    # Attach two files to graduation and one each to the others.
    for idx, eid in enumerate(created_ids):
        r1 = await _upload(async_client, f"{BASE}/workers/me/education/{eid}/files", label="marksheet", name=f"m{idx}.pdf")
        assert r1.status_code == 201, r1.text
        if idx == 2:
            r2 = await _upload(async_client, f"{BASE}/workers/me/education/{eid}/files", label="degree", name="deg.png", data=PNG_BYTES)
            assert r2.status_code == 201, r2.text
            assert len(r2.json()["files"]) == 2
            # Live file responses never expose document_id or sha256.
            for f in r2.json()["files"]:
                assert "document_id" not in f and "sha256" not in f

    # Verify ordering: phd, post_graduation, graduation, class_12, class_10.
    mine = (await async_client.get(f"{BASE}/workers/me/credentials")).json()
    assert [e["level"] for e in mine["education"]] == ["phd", "post_graduation", "graduation", "class_12", "class_10"]
    assert mine["education"][1]["marks_out_of"] == 4.0
    assert mine["education"][2]["marks_out_of"] == 10.0

    # Neutral title without employee name, owned by org id, under people.credential.
    for stored in fakes["docs"].stored.values():
        assert stored["subject_type"] == CREDENTIAL_SUBJECT
        assert "Riya" not in stored["title"] and "Sharma" not in stored["title"]


async def test_education_validation_rules_and_level_change(async_client, db_session, fakes):
    await _make_worker(db_session)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    url = f"{BASE}/workers/me/education"

    # Disallowed field for level -> 422; null -> ok.
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "stream": "Sci"})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "degree": "BA"})).status_code == 422
    assert (await async_client.post(url, json={"level": "graduation", "institution": "U", "degree": "BSc", "board": "CBSE"})).status_code == 422
    ok_null = await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "degree": None, "stream": None})
    assert ok_null.status_code == 201, ok_null.text

    # Missing required fields.
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S"})).status_code == 422
    assert (await async_client.post(url, json={"level": "diploma", "institution": "Poly"})).status_code == 422
    assert (await async_client.post(url, json={"level": "other", "institution": "Inst"})).status_code == 422

    # Year and marks bounds.
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "start_year": 1949})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "end_year": date.today().year + 11})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "start_year": 2020, "end_year": 2019})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "still_studying": True, "end_year": 2025})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "marks_type": "percent", "marks_value": 101})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "marks_type": "cgpa", "marks_value": 10.5})).status_code == 422
    assert (await async_client.post(url, json={"level": "class_10", "institution": "S", "board": "CBSE", "marks_value": 80})).status_code == 422

    # Changing level clears fields the new level does not have.
    c12 = (await async_client.post(url, json={"level": "class_12", "institution": "DPS", "board": "CBSE", "stream": "PCM"})).json()
    switched = await async_client.patch(f"{url}/{c12['id']}", json={"level": "graduation", "degree": "B.Tech"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["board"] is None and switched.json()["stream"] is None and switched.json()["degree"] == "B.Tech"
    assert switched.json()["version"] == 2


async def test_certificate_validation_and_is_expired(async_client, db_session, fakes):
    worker = await _make_worker(db_session)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    url = f"{BASE}/workers/me/certificates"

    assert (await async_client.post(url, json={"name": "Bad", "link": "javascript:alert(1)"})).status_code == 422
    assert (await async_client.post(url, json={"name": "Bad", "link": "ftp://example.com/c"})).status_code == 422
    assert (await async_client.post(url, json={"name": "Bad", "link": "https://a.test/" + "x" * 500})).status_code == 422
    assert (await async_client.post(url, json={"name": "Bad", "issued_on": "2025-05-01", "expires_on": "2025-04-01"})).status_code == 422

    past = (date.today() - timedelta(days=5)).isoformat()
    future = (date.today() + timedelta(days=30)).isoformat()
    c_exp = (await async_client.post(url, json={"name": "Expired", "expires_on": past, "link": "https://certs.test/1"})).json()
    c_ok = (await async_client.post(url, json={"name": "Active", "expires_on": future})).json()
    assert c_exp["is_expired"] is True and c_ok["is_expired"] is False

    # Label for certificates must be 'file'.
    assert (await _upload(async_client, f"{url}/{c_exp['id']}/files", label="marksheet")).status_code == 422
    assert (await _upload(async_client, f"{url}/{c_exp['id']}/files", label="file")).status_code == 201

    # Certificate with link only (no file) can be verified; without link or file cannot.
    as_actor(VERIFIER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_VERIFY]))
    assert (await async_client.post(f"{BASE}/workers/{worker.id}/certificates/{c_ok['id']}/verify", json={"version": c_ok["version"]})).status_code == 409
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    c_link_res = (await async_client.post(url, json={"name": "AWS", "link": "https://certs.test/aws"})).json()
    as_actor(VERIFIER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_VERIFY]))
    verified = await async_client.post(
        f"{BASE}/workers/{worker.id}/certificates/{c_link_res['id']}/verify", json={"version": c_link_res["version"]}
    )
    assert verified.status_code == 200 and verified.json()["status"] == "verified"


async def test_permissions_alone_unit_reach_and_second_org(async_client, db_session, fakes):
    worker_a = await _make_worker(db_session, user_id=EMP_USER_ID, unit_id=UNIT_A)
    worker_b = await _make_worker(db_session, user_id=SECOND_USER_ID, unit_id=UNIT_B, first_name="Sam")
    worker_other = await _make_worker(db_session, org_id=OTHER_ORG_ID, user_id=uuid.uuid4(), unit_id=UNIT_A)

    # Employee without submit_own can read own, cannot write own, cannot see HR routes.
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/me/credentials")).status_code == 200
    assert (await async_client.post(f"{BASE}/workers/me/education", json={"level": "class_10", "institution": "S", "board": "CBSE"})).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/credentials")).status_code == 403

    # Employee with submit_own creates an entry and uploads a file.
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    entry = (await async_client.post(f"{BASE}/workers/me/education", json={"level": "class_10", "institution": "S", "board": "CBSE"})).json()
    entry = (await _upload(async_client, f"{BASE}/workers/me/education/{entry['id']}/files")).json()
    file_id = entry["files"][0]["id"]

    # read only: can look and open file, cannot edit, verify, or view history.
    as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_READ]))
    cred = await async_client.get(f"{BASE}/workers/{worker_a.id}/credentials")
    assert cred.status_code == 200
    assert cred.json()["can_manage"] is False and cred.json()["can_verify"] is False
    assert cred.json()["education"][0]["added_by"] == str(EMP_USER_ID)
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/files/{file_id}")).status_code == 200
    assert (await async_client.patch(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}", json={"institution": "X"})).status_code == 403
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/verify", json={"version": entry["version"]})).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/history")).status_code == 403

    # manage only: cannot read HR credentials, cannot open file, cannot view history, cannot verify.
    as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_MANAGE]))
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/credentials")).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/files/{file_id}")).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/history")).status_code == 403
    assert (await async_client.post(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/verify", json={"version": entry["version"]})).status_code == 403
    patched = await async_client.patch(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}", json={"institution": "DPS New"})
    assert patched.status_code == 200
    entry = patched.json()

    # verify only: cannot read HR credentials, cannot edit, cannot view history.
    as_actor(VERIFIER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_VERIFY]))
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/credentials")).status_code == 403
    assert (await async_client.patch(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}", json={"institution": "Nope"})).status_code == 403
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/history")).status_code == 403
    verified = await async_client.post(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/verify", json={"version": entry["version"]})
    assert verified.status_code == 200 and verified.json()["status"] == "verified"

    # read + verify: can view history; cannot edit.
    as_actor(VERIFIER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_READ, permissions.EMPLOYEE_FILE_VERIFY]))
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/history")).status_code == 200
    assert (await async_client.patch(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}", json={"institution": "Nope"})).status_code == 403

    # Unit reach: HR limited to UNIT_A cannot reach worker_b (UNIT_B) or worker_other (other org).
    as_actor(
        HR_USER_ID,
        perms=ALL_FILE_HR,
        unit_scopes={code: frozenset([UNIT_A]) for code in ALL_FILE_HR},
    )
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/credentials")).status_code == 200
    assert (await async_client.get(f"{BASE}/workers/{worker_b.id}/credentials")).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/{worker_other.id}/credentials")).status_code == 404
    assert (await async_client.get(f"{BASE}/workers/{uuid.uuid4()}/credentials")).status_code == 404

    # History requires reach on BOTH read and (manage or verify).
    as_actor(
        HR_USER_ID,
        perms=frozenset([permissions.EMPLOYEE_FILE_READ, permissions.EMPLOYEE_FILE_MANAGE]),
        unit_scopes={
            permissions.EMPLOYEE_FILE_READ: frozenset([UNIT_A]),
            permissions.EMPLOYEE_FILE_MANAGE: frozenset([UNIT_B]),
        },
    )
    assert (await async_client.get(f"{BASE}/workers/{worker_a.id}/education/{entry['id']}/history")).status_code == 404


async def test_hr_only_hidden_everywhere_including_superuser_and_hr_self(async_client, db_session, fakes):
    emp = await _make_worker(db_session, user_id=EMP_USER_ID)

    # Employee cannot create hr_only via /me.
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    assert (await async_client.post(f"{BASE}/workers/me/extra-documents", json={"name": "Mine", "document_type": "other", "hr_only": True})).status_code == 403
    emp_doc = (await async_client.post(f"{BASE}/workers/me/extra-documents", json={"name": "My Medical", "document_type": "medical"})).json()

    # HR cannot hide a document created by the employee (409).
    as_actor(HR_USER_ID, perms=ALL_FILE_HR)
    hide_emp_doc = await async_client.patch(f"{BASE}/workers/{emp.id}/extra-documents/{emp_doc['id']}", json={"hr_only": True})
    assert hide_emp_doc.status_code == 409

    # HR cannot set hr_only on their own record (even superuser -> 409).
    hr_worker = await _make_worker(db_session, user_id=HR_USER_ID, first_name="HR")
    as_actor(HR_USER_ID, perms=ALL_FILE_HR, is_superuser=True)
    assert (await async_client.post(f"{BASE}/workers/{hr_worker.id}/extra-documents", json={"name": "Self", "document_type": "other", "hr_only": True})).status_code == 409

    # Another HR user creates an hr_only document on hr_worker's record and attaches a file.
    as_actor(VERIFIER_ID, perms=ALL_FILE_HR)
    secret = (await async_client.post(
        f"{BASE}/workers/{hr_worker.id}/extra-documents",
        json={"name": "Police Report", "document_type": "other", "note": "Confidential", "hr_only": True},
    )).json()
    secret = (await _upload(async_client, f"{BASE}/workers/{hr_worker.id}/extra-documents/{secret['id']}/files", label="file")).json()
    secret_file_id = secret["files"][0]["id"]

    # Rejecting an hr_only document sends NO notice.
    rej = await async_client.post(
        f"{BASE}/workers/{hr_worker.id}/extra-documents/{secret['id']}/reject",
        json={"version": secret["version"], "reason": "Re-scan"},
    )
    assert rej.status_code == 200
    assert fakes["notices"] == []

    # Now even as SUPERUSER on their own record, every route returns 404 or omits it completely!
    as_actor(HR_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)
    assert (await async_client.get(f"{BASE}/workers/me/credentials")).json()["documents"] == []
    assert (await async_client.get(f"{BASE}/workers/{hr_worker.id}/credentials")).json()["documents"] == []
    sid = secret["id"]
    for method, path, body in (
        ("GET", f"{BASE}/workers/me/extra-documents/{sid}/files/{secret_file_id}", None),
        ("PATCH", f"{BASE}/workers/me/extra-documents/{sid}", {"name": "Peek"}),
        ("DELETE", f"{BASE}/workers/me/extra-documents/{sid}", None),
        ("POST", f"{BASE}/workers/me/extra-documents/{sid}/files", {"label": "file", "file_name": "a.pdf", "content_base64": _b64(PDF_BYTES)}),
        ("DELETE", f"{BASE}/workers/me/extra-documents/{sid}/files/{secret_file_id}", None),
        ("GET", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/files/{secret_file_id}", None),
        ("GET", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/history", None),
        ("PATCH", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}", {"name": "Peek"}),
        ("DELETE", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}", None),
        ("POST", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/files", {"label": "file", "file_name": "a.pdf", "content_base64": _b64(PDF_BYTES)}),
        ("DELETE", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/files/{secret_file_id}", None),
        ("POST", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/verify", {"version": 2}),
        ("POST", f"{BASE}/workers/{hr_worker.id}/extra-documents/{sid}/reject", {"version": 2, "reason": "x"}),
    ):
        res = await async_client.request(method, path, json=body)
        assert res.status_code == 404, f"{method} {path} returned {res.status_code}: {res.text}"

    # HR can set hr_only on a document for a worker without a login.
    no_login = await _make_worker(db_session, user_id=None, first_name="NoLogin")
    as_actor(HR_USER_ID, perms=ALL_FILE_HR)
    res = await async_client.post(f"{BASE}/workers/{no_login.id}/extra-documents", json={"name": "BGV", "document_type": "other", "hr_only": True})
    assert res.status_code == 201 and res.json()["hr_only"] is True


async def test_self_verify_refused_stale_version_verified_lifecycle_and_history(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    entry = (await async_client.post(f"{BASE}/workers/me/education", json={"level": "class_10", "institution": "Old School", "board": "CBSE"})).json()
    entry = (await _upload(async_client, f"{BASE}/workers/me/education/{entry['id']}/files", label="marksheet", name="v1.pdf")).json()
    file1_id = entry["files"][0]["id"]

    # Superuser cannot verify or reject their own entry (403).
    as_actor(EMP_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)
    assert (await async_client.post(f"{BASE}/workers/{worker.id}/education/{entry['id']}/verify", json={"version": entry["version"]})).status_code == 403
    assert (await async_client.post(f"{BASE}/workers/{worker.id}/education/{entry['id']}/reject", json={"version": entry["version"], "reason": "Self"})).status_code == 403

    # Someone else verifies; stale version -> 409 ENTRY_CHANGED.
    as_actor(VERIFIER_ID, perms=ALL_FILE_HR)
    stale = await async_client.post(f"{BASE}/workers/{worker.id}/education/{entry['id']}/verify", json={"version": 1})
    assert stale.status_code == 409 and stale.json()["code"] == "ENTRY_CHANGED"
    verified = await async_client.post(f"{BASE}/workers/{worker.id}/education/{entry['id']}/verify", json={"version": entry["version"]})
    assert verified.status_code == 200 and verified.json()["status"] == "verified"
    assert verified.json()["checked_by"] == str(VERIFIER_ID)
    assert verified.json()["checked_at"].endswith("Z") or "+" in verified.json()["checked_at"]

    # Employee cannot delete a verified entry or its file (409).
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    assert (await async_client.delete(f"{BASE}/workers/me/education/{entry['id']}")).status_code == 409
    assert (await async_client.delete(f"{BASE}/workers/me/education/{entry['id']}/files/{file1_id}")).status_code == 409

    # Employee changing details sends verified -> to_verify.
    changed = await async_client.patch(f"{BASE}/workers/me/education/{entry['id']}", json={"institution": "Updated School"})
    assert changed.status_code == 200
    assert changed.json()["status"] == "to_verify" and changed.json()["checked_at"] is None
    assert changed.json()["version"] == verified.json()["version"] + 1

    # Re-verify, then HR removes the file -> kept in history, NOT openable by employee.
    as_actor(VERIFIER_ID, perms=ALL_FILE_HR)
    v2 = (await async_client.post(f"{BASE}/workers/{worker.id}/education/{entry['id']}/verify", json={"version": changed.json()["version"]})).json()
    del_file = await async_client.delete(f"{BASE}/workers/{worker.id}/education/{entry['id']}/files/{file1_id}")
    assert del_file.status_code == 204
    history = (await async_client.get(f"{BASE}/workers/{worker.id}/education/{entry['id']}/history")).json()
    assert history["status"] == "to_verify" and history["version"] == v2["version"] + 1
    assert len(history["files"]) == 1
    assert history["files"][0]["is_removed"] is True
    assert history["files"][0]["removed_by"] == str(VERIFIER_ID)
    assert history["files"][0]["removed_at"] is not None

    as_actor(EMP_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/me/education/{entry['id']}/files/{file1_id}")).status_code == 404

    # Rejection notice: neutral body, correct link per kind.
    as_actor(VERIFIER_ID, perms=ALL_FILE_HR)
    edu_for_rej = (await _upload(async_client, f"{BASE}/workers/{worker.id}/education/{entry['id']}/files", label="marksheet")).json()
    rej_edu = await async_client.post(
        f"{BASE}/workers/{worker.id}/education/{entry['id']}/reject",
        json={"version": edu_for_rej["version"], "reason": "Blurry Class 10 scan"},
    )
    assert rej_edu.status_code == 200
    assert len(fakes["notices"]) == 1
    note = fakes["notices"][0]
    assert note["event_type"] == "people.credential.rejected.v1"
    assert note["title"] == "A document needs your attention"
    assert note["action_url"] == "/people/my-education"
    assert "class_10" not in note["body"].lower() and "Blurry" not in note["body"] and "Updated School" not in note["body"]

    doc_entry = (await async_client.post(f"{BASE}/workers/{worker.id}/extra-documents", json={"name": "Secret Medical Name", "document_type": "medical"})).json()
    doc_entry = (await _upload(async_client, f"{BASE}/workers/{worker.id}/extra-documents/{doc_entry['id']}/files", label="file")).json()
    rej_doc = await async_client.post(
        f"{BASE}/workers/{worker.id}/extra-documents/{doc_entry['id']}/reject",
        json={"version": doc_entry["version"], "reason": "Expired stamp"},
    )
    assert rej_doc.status_code == 200
    assert fakes["notices"][1]["action_url"] == "/people/my-documents"
    assert "Secret Medical" not in fakes["notices"][1]["body"] and "Expired stamp" not in fakes["notices"][1]["body"]


async def test_limits_content_types_storage_failure_and_subject_access(async_client, db_session, fakes):
    worker = await _make_worker(db_session)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))

    # Fake .pdf with plain text -> 422; PNG with .jpg extension -> stored as image/png .png; JPEG ok.
    entry = (await async_client.post(f"{BASE}/workers/me/certificates", json={"name": "Cert 0"})).json()
    bad_type = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name="fake.pdf", data=b"not a pdf")
    assert bad_type.status_code == 422
    png_ok = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name="../weird name.jpg", data=PNG_BYTES)
    assert png_ok.status_code == 201
    assert png_ok.json()["files"][0]["mime_type"] == "image/png"
    assert png_ok.json()["files"][0]["file_name"] == "weird_name.png"
    jpg_ok = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name="photo.bin", data=JPEG_BYTES)
    assert jpg_ok.status_code == 201 and jpg_ok.json()["files"][1]["mime_type"] == "image/jpeg"

    # Storage failure leaves no file row and no version bump.
    version_before = jpg_ok.json()["version"]
    fakes["docs"].down = True
    failed = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name="fail.pdf")
    assert failed.status_code == 503
    fakes["docs"].down = False
    after_fail = (await async_client.get(f"{BASE}/workers/me/credentials")).json()["certificates"][0]
    assert after_fail["version"] == version_before and len(after_fail["files"]) == 2
    rows = (await db_session.execute(select(WorkerCredentialFile).where(WorkerCredentialFile.entry_id == uuid.UUID(entry["id"])))).scalars().all()
    assert len(rows) == 2

    # 10-file limit per entry.
    for i in range(8):
        r = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name=f"f{i}.pdf")
        assert r.status_code == 201
    eleventh = await _upload(async_client, f"{BASE}/workers/me/certificates/{entry['id']}/files", label="file", name="f11.pdf")
    assert eleventh.status_code == 409 and eleventh.json()["code"] == "FILE_LIMIT"

    # 50-entry limit per kind.
    for i in range(49):
        r = await async_client.post(f"{BASE}/workers/me/certificates", json={"name": f"Cert {i + 1}"})
        assert r.status_code == 201
    fifty_first = await async_client.post(f"{BASE}/workers/me/certificates", json={"name": "Cert 51"})
    assert fifty_first.status_code == 409 and fifty_first.json()["code"] == "ENTRY_LIMIT"

    # people.credential stays unknown to /internal/subject-access (404).
    as_actor(HR_USER_ID, perms=ALL_PEOPLE_PERMISSIONS, is_superuser=True)
    sa = await async_client.get(f"{BASE}/internal/subject-access/people.credential/{entry['id']}")
    assert sa.status_code == 404


async def test_onboarding_old_new_both_neither_and_closes_task(async_client, db_session, fakes):
    # Require only education.
    as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_READ, permissions.EMPLOYEE_MANAGE, *ALL_FILE_HR]))
    req = await async_client.put(f"{BASE}/onboarding/requirements", json={"required": ["education"]})
    assert req.status_code == 200

    worker = await _make_worker(db_session, user_id=EMP_USER_ID)

    def edu_status(body: dict) -> str:
        return next(i["status"] for i in body["items"] if i["code"] == "education")

    # Neither -> pending, close returns False.
    ob = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    assert edu_status(ob) == "pending" and ob["complete"] is False
    assert await outbox_tasks.close_onboarding_if_complete(db_session, TEST_ORG_ID, worker.id) is False

    # Extra doc and certificate never affect onboarding.
    extra = (await async_client.post(f"{BASE}/workers/{worker.id}/extra-documents", json={"name": "X", "document_type": "other"})).json()
    extra = (await _upload(async_client, f"{BASE}/workers/{worker.id}/extra-documents/{extra['id']}/files", label="file")).json()
    await async_client.post(f"{BASE}/workers/{worker.id}/extra-documents/{extra['id']}/verify", json={"version": extra["version"]})
    assert edu_status((await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()) == "pending"

    # New education entry to_verify -> uploaded.
    edu = (await async_client.post(f"{BASE}/workers/{worker.id}/education", json={"level": "graduation", "institution": "Uni", "degree": "BSc"})).json()
    edu = (await _upload(async_client, f"{BASE}/workers/{worker.id}/education/{edu['id']}/files", label="degree")).json()
    assert edu_status((await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()) == "uploaded"

    # Verifying the education entry completes onboarding AND queues the close outbox task!
    as_actor(VERIFIER_ID, perms=ALL_FILE_HR | frozenset([permissions.EMPLOYEE_READ]))
    v = await async_client.post(f"{BASE}/workers/{worker.id}/education/{edu['id']}/verify", json={"version": edu["version"]})
    assert v.status_code == 200
    ob = (await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()
    assert edu_status(ob) == "verified" and ob["complete"] is True
    closes = (await db_session.execute(
        select(Outbox).where(Outbox.event_type == outbox_tasks.CLOSE_EVENT, Outbox.aggregate_id == worker.id)
    )).scalars().all()
    assert len(closes) == 1

    # Soft-deleting the verified entry drops onboarding back to pending.
    as_actor(HR_USER_ID, perms=ALL_FILE_HR | frozenset([permissions.EMPLOYEE_READ]))
    assert (await async_client.delete(f"{BASE}/workers/{worker.id}/education/{edu['id']}")).status_code == 204
    assert edu_status((await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()) == "pending"

    # Old WorkerDocument verified only -> verified.
    legacy_doc_id = uuid.uuid4()
    db_session.add(WorkerDocument(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_id=worker.id,
        document_type="education",
        document_id=legacy_doc_id,
        file_name="legacy_degree.pdf",
        status="verified",
        verified=True,
        verified_at=datetime.now(timezone.utc),
    ))
    await db_session.flush()
    assert edu_status((await async_client.get(f"{BASE}/workers/{worker.id}/onboarding")).json()) == "verified"
    assert await outbox_tasks.close_onboarding_if_complete(db_session, TEST_ORG_ID, worker.id) is True

    # earlier_upload appears read-only and link works for both HR and employee.
    hr_creds = (await async_client.get(f"{BASE}/workers/{worker.id}/credentials")).json()
    assert hr_creds["earlier_upload"]["file_name"] == "legacy_degree.pdf"
    assert hr_creds["earlier_upload"]["read_only"] is True
    assert (await async_client.get(f"{BASE}/workers/{worker.id}/credentials/earlier-upload/file")).status_code == 200
    as_actor(EMP_USER_ID, perms=frozenset())
    assert (await async_client.get(f"{BASE}/workers/me/credentials/earlier-upload/file")).status_code == 200


async def test_training_certificates_visibility(async_client, db_session, fakes):
    worker = await _make_worker(db_session, user_id=EMP_USER_ID)
    course = TrainingCourse(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="SEC-101", title="Security Basics",
        category="security", delivery="online", duration_hours=2,
    )
    session_row = TrainingSession(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, course_id=course.id,
        starts_at=datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
        ends_at=datetime(2025, 1, 1, 11, 0, tzinfo=timezone.utc),
        status="completed",
    )
    enrollment = TrainingEnrollment(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, session_id=session_row.id, worker_id=worker.id,
        user_id=worker.user_id, unit_id=worker.unit_id, source="self", status="completed",
        certificate_number="TRN-2025-001", certificate_issued_on=date(2025, 1, 2),
        certificate_expires_on=date(2025, 2, 1),
    )
    db_session.add_all([course, session_row, enrollment])
    await db_session.flush()

    # Employee always sees own training certificates.
    as_actor(EMP_USER_ID, perms=frozenset())
    mine = (await async_client.get(f"{BASE}/workers/me/credentials")).json()
    assert len(mine["training_certificates"]) == 1
    assert mine["training_certificates"][0]["certificate_number"] == "TRN-2025-001"
    assert mine["training_certificates"][0]["is_expired"] is True

    # HR without training.read sees [].
    as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_READ]))
    assert (await async_client.get(f"{BASE}/workers/{worker.id}/credentials")).json()["training_certificates"] == []

    # HR with training.read covering worker sees it.
    as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_READ, permissions.TRAINING_READ]))
    assert len((await async_client.get(f"{BASE}/workers/{worker.id}/credentials")).json()["training_certificates"]) == 1


async def test_open_file_logs_access_committed_per_request(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cred_open.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def one_session():
        async with factory() as s:
            yield s

    docs = FakeDocuments()
    async with factory() as s:
        worker = await _make_worker(s, user_id=EMP_USER_ID)
        await s.commit()
        wid = worker.id

    app.dependency_overrides[get_db] = one_session
    app.dependency_overrides[get_identity_client] = FakeIdentity
    app.dependency_overrides[get_documents_client] = lambda: docs
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
            entry = (await client.post(f"{BASE}/workers/me/education", json={"level": "class_10", "institution": "S", "board": "CBSE"})).json()
            entry = (await _upload(client, f"{BASE}/workers/me/education/{entry['id']}/files", label="marksheet")).json()
            fid = entry["files"][0]["id"]

            as_actor(HR_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_READ]))
            opened = await client.get(f"{BASE}/workers/{wid}/education/{entry['id']}/files/{fid}")
            assert opened.status_code == 200
    finally:
        app.dependency_overrides.clear()

    async with factory() as s:
        logs = (await s.execute(
            select(SensitiveAccessLog).where(SensitiveAccessLog.worker_id == wid, SensitiveAccessLog.action == "open")
        )).scalars().all()
        assert len(logs) == 1
        assert logs[0].target == f"education:{entry['id']}"
    await engine.dispose()


async def test_documents_client_store_credential_payload():
    import json

    captured: list[dict] = []
    doc_id = uuid.uuid4()
    entry_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(201, json={"id": str(doc_id)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://docs.internal") as http:
        client = DocumentsClient(http, internal_token="tok")
        stored_id = await client.store_credential_file(
            TEST_ORG_ID,
            entry_id,
            file_name="marksheet.pdf",
            mime_type="application/pdf",
            content=PDF_BYTES,
            title="Employee education file",
        )
    assert stored_id == doc_id
    payload = captured[0]["body"]
    assert payload["organization_id"] == str(TEST_ORG_ID)
    assert payload["owner_user_id"] == str(TEST_ORG_ID)
    assert payload["category_code"] == "employee_record"
    assert payload["subject"] == {"type": CREDENTIAL_SUBJECT, "id": str(entry_id)}
    assert payload["title"] == "Employee education file"


async def test_employee_cannot_remove_what_was_verified_or_added_by_hr(async_client, db_session, fakes):
    worker = await _make_worker(db_session)
    mine, theirs = f"{BASE}/workers/me/extra-documents", f"{BASE}/workers/{worker.id}/extra-documents"
    body = {"name": "Medical report", "document_type": "medical"}

    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    entry = (await async_client.post(mine, json=body)).json()
    entry = (await _upload(async_client, f"{mine}/{entry['id']}/files", label="file")).json()
    url, first_file = f"{mine}/{entry['id']}", entry["files"][0]["id"]
    assert entry["can_remove"] and entry["files"][0]["can_remove"]

    as_actor(HR_USER_ID, perms=ALL_FILE_HR)
    res = await async_client.post(f"{theirs}/{entry['id']}/verify", json={"version": entry["version"]})
    assert res.status_code == 200, res.text

    # Changing a verified entry first does not open a way around the rule; a file added since may go.
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    changed = (await async_client.patch(url, json={"name": "Medical report 2"})).json()
    assert changed["status"] == "to_verify" and not changed["can_remove"] and not changed["files"][0]["can_remove"]
    for path in (url, f"{url}/files/{first_file}"):
        res = await async_client.delete(path)
        assert res.status_code == 409 and res.json()["code"] == "ENTRY_VERIFIED", res.text
    added = (await _upload(async_client, f"{url}/files", label="file", name="new.pdf")).json()
    new_file = next(f for f in added["files"] if f["id"] != first_file)
    assert (await async_client.delete(f"{url}/files/{new_file['id']}")).status_code == 204

    # A rejection gives it back to the employee.
    as_actor(HR_USER_ID, perms=ALL_FILE_HR)
    version = (await async_client.get(f"{BASE}/workers/{worker.id}/credentials")).json()["documents"][0]["version"]
    res = await async_client.post(f"{theirs}/{entry['id']}/reject", json={"version": version, "reason": "Unreadable"})
    assert res.status_code == 200, res.text
    from_hr = (await async_client.post(theirs, json=body)).json()

    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    assert (await async_client.delete(url)).status_code == 204
    res = await async_client.delete(f"{mine}/{from_hr['id']}")
    assert res.status_code == 409 and res.json()["code"] == "ENTRY_ADDED_BY_HR", res.text

    # Once the employee has put a file on it, HR can no longer hide it from them.
    assert (await _upload(async_client, f"{mine}/{from_hr['id']}/files", label="file")).status_code == 201
    as_actor(HR_USER_ID, perms=ALL_FILE_HR)
    res = await async_client.patch(f"{theirs}/{from_hr['id']}", json={"hr_only": True})
    assert res.status_code == 409 and res.json()["code"] == "HR_ONLY_FORBIDDEN", res.text


async def test_malformed_link_is_refused(async_client, db_session, fakes):
    await _make_worker(db_session)
    as_actor(EMP_USER_ID, perms=frozenset([permissions.EMPLOYEE_FILE_SUBMIT_OWN]))
    res = await async_client.post(f"{BASE}/workers/me/certificates", json={"name": "AWS", "link": "http://[bad"})
    assert res.status_code == 422, res.text


def test_no_nulls_last_in_queries():
    """MySQL and MariaDB have no NULLS LAST/FIRST and answer 500; SQLite accepts it, so other tests can't notice."""
    services = Path(__file__).resolve().parent.parent / "services"
    offenders = [p.name for p in services.rglob("*.py") if re.search(r"nulls_?(last|first)\(", p.read_text())]
    assert offenders == []
