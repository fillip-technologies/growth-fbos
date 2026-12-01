"""/internal/subject-documents: the documents attached to a record, by category, for evidence checks."""

import base64
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

STORE = "/api/documents/v1/internal/documents"
LOOKUP = "/api/documents/v1/internal/subject-documents"
TASK = "task.task"


async def attach(client, task_id: uuid.UUID, category: str = "contract") -> dict:
    body = {
        "file_name": "approval.pdf", "mime_type": "application/pdf",
        "content_base64": base64.b64encode(b"%PDF-1.7 signed").decode(),
        "category_code": category, "title": "Client approval", "subject": {"type": TASK, "id": str(task_id)},
    }
    res = await client.post(STORE, json=body)
    assert res.status_code == 201, res.json()
    return res.json()


async def test_a_records_documents_come_with_their_category(async_client):
    task_id = uuid.uuid4()
    doc = await attach(async_client, task_id)
    await attach(async_client, uuid.uuid4())  # another record's

    res = await async_client.get(LOOKUP, params={"organization_id": str(TEST_ORG_ID), "subject_type": TASK, "subject_id": str(task_id)})
    assert res.status_code == 200, res.text
    [found] = res.json()["data"]
    assert (found["document_id"], found["category_code"]) == (doc["id"], "contract")


async def test_only_documents_attached_since_a_moment_and_only_the_organizations(async_client):
    task_id = uuid.uuid4()
    await attach(async_client, task_id)
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    params = {"organization_id": str(TEST_ORG_ID), "subject_type": TASK, "subject_id": str(task_id)}
    assert (await async_client.get(LOOKUP, params={**params, "linked_since": later})).json()["data"] == []
    other_org = {**params, "organization_id": str(uuid.uuid4())}
    assert (await async_client.get(LOOKUP, params=other_org)).json()["data"] == []
