"""Tests for Documents internal subject impact & cleanup endpoints (DEL-5)."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.document import (
    Document,
    DocumentAccessLog,
    DocumentCategory,
    DocumentGrant,
    DocumentLink,
    DocumentShare,
    DocumentVersion,
    StorageObject,
    UploadSession,
)
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/documents/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def _create_doc_with_links(
    db: AsyncSession,
    org_id: uuid.UUID,
    links: list[tuple[str, uuid.UUID]],
) -> tuple[Document, StorageObject]:
    cat = (
        await db.execute(select(DocumentCategory).where(DocumentCategory.organization_id == org_id).limit(1))
    ).scalar_one_or_none()
    if cat is None:
        cat = DocumentCategory(organization_id=org_id, code="general", name="General")
        db.add(cat)
        await db.flush()

    doc = Document(
        organization_id=org_id,
        category_id=cat.id,
        code=f"DOC-{uuid.uuid4().hex[:8]}",
        title="Contract PDF",
        owner_user_id=TEST_USER_ID,
    )
    db.add(doc)
    await db.flush()

    storage = StorageObject(
        bucket="test-bucket",
        object_key=f"objs/{uuid.uuid4().hex}",
        size_bytes=1234,
        mime_type="application/pdf",
        sha256="a" * 64,
    )
    db.add(storage)
    await db.flush()

    db.add(DocumentVersion(document_id=doc.id, storage_object_id=storage.id, version_no=1, file_name="file.pdf"))
    db.add(DocumentGrant(document_id=doc.id, principal_type="user", principal_id=TEST_USER_ID))
    db.add(DocumentShare(document_id=doc.id, token_hash=uuid.uuid4().hex))
    db.add(DocumentAccessLog(document_id=doc.id, action="view"))
    for stype, sid in links:
        db.add(DocumentLink(document_id=doc.id, subject_type=stype, subject_id=sid))
    await db.commit()
    return doc, storage


async def test_deletes_unshared_document_and_keeps_shared_document(async_client, db_session: AsyncSession):
    task_id = uuid.uuid4()
    other_project_id = uuid.uuid4()

    exclusive_doc, exclusive_storage = await _create_doc_with_links(
        db_session, TEST_ORG_ID, [("delivery.task", task_id)]
    )
    shared_doc, shared_storage = await _create_doc_with_links(
        db_session, TEST_ORG_ID, [("task", task_id), ("delivery.work_unit", other_project_id)]
    )
    # Other org upload session + link on same UUID must stay untouched
    other_doc, _ = await _create_doc_with_links(db_session, OTHER_ORG_ID, [("delivery.task", task_id)])

    upload = UploadSession(
        organization_id=TEST_ORG_ID,
        file_name="pending.pdf",
        mime_type="application/pdf",
        size_bytes=100,
        sha256="b" * 64,
        category_code="general",
        link_subject_type="delivery.task",
        link_subject_id=task_id,
        upload_url="http://example.com/upload",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db_session.add(upload)
    await db_session.commit()

    impact = await async_client.get(f"{BASE}/task/{task_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert impact.status_code == 200
    data = impact.json()
    deletes = {r["kind"]: r["count"] for r in data["deletes"]}
    unlinks = {r["kind"]: r["count"] for r in data["unlinks"]}
    assert deletes == {"documents": 1}
    assert unlinks == {"document_links": 1}

    res = await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 204
    # Idempotent second call
    res2 = await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res2.status_code == 204

    assert (await db_session.get(Document, exclusive_doc.id)) is None
    assert (await db_session.get(StorageObject, exclusive_storage.id)) is None
    assert (await db_session.get(Document, shared_doc.id)) is not None
    assert (await db_session.get(StorageObject, shared_storage.id)) is not None
    assert (
        await db_session.execute(
            select(func.count()).select_from(DocumentLink).where(DocumentLink.document_id == shared_doc.id)
        )
    ).scalar_one() == 1

    await db_session.refresh(upload)
    assert upload.link_subject_type is None
    assert upload.link_subject_id is None

    # Other org untouched
    assert (await db_session.get(Document, other_doc.id)) is not None


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "doc-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/task/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/task/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "doc-secret"},
    )
    assert r_ok.status_code == 200
