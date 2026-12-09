"""M5 Policy & SOP lifecycle: create, draft/publish, revisions, acknowledge idempotency & retire."""
import uuid

import pytest

import permissions
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def test_policy_and_sop_versions_publish_and_acknowledgement_flow(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_ACKNOWLEDGE, permissions.POLICY_MANAGE)

    # Create SOP v1 in draft -> cannot acknowledge until published.
    created = await admin.post(
        f"{BASE}/policies",
        json={
            "code": "SOP-SEC-01",
            "title": "Incident Response SOP",
            "kind": "sop",
            "category": "security",
            "summary": "Steps for handling production incidents",
            "content": "1. Triage\n2. Contain\n3. Postmortem",
            "review_by": "2027-06-01",
        },
    )
    assert created.status_code == 201, created.text
    sop = created.json()
    assert (sop["code"], sop["kind"], sop["status"], sop["version_no"]) == ("SOP-SEC-01", "sop", "draft", 1)
    assert (await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")).status_code == 409

    # Publish v1 -> can acknowledge idempotently.
    pub = await admin.post(f"{BASE}/policies/{sop['id']}/publish")
    assert pub.status_code == 200 and pub.json()["status"] == "active"

    # Publishing prevents mutating v1 content directly without creating a new version.
    assert (
        await admin.patch(f"{BASE}/policies/{sop['id']}", json={"content": "Tampered"})
    ).status_code == 409

    ack1 = await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    assert ack1.status_code == 200 and ack1.json()["policy_version"] == 1
    ack_dup = await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    assert ack_dup.status_code == 200 and ack_dup.json()["id"] == ack1.json()["id"]

    # Create and immediately publish v2 -> old v1 superseded, user needs fresh ack for v2!
    v2 = await admin.post(
        f"{BASE}/policies/{sop['id']}/versions",
        json={
            "content": "1. Triage\n2. Contain\n3. Notify CISO\n4. Postmortem",
            "document_id": str(uuid.uuid4()),
            "publish": True,
        },
    )
    assert v2.status_code == 201
    v2_body = v2.json()
    assert v2_body["version_no"] == 2 and v2_body["acknowledged_by_me"] is False
    assert [v["status"] for v in v2_body["versions"]] == ["published", "superseded"]

    # Ack v2 and verify version filter on /acknowledgements.
    await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    acks_v2 = (await admin.get(f"{BASE}/policies/{sop['id']}/acknowledgements", params={"version_no": 2})).json()
    assert len(acks_v2) == 1 and acks_v2[0]["policy_version"] == 2

    # List filter by kind=sop and review_due_before.
    listed = (await admin.get(f"{BASE}/policies", params={"kind": "sop", "review_due_before": "2027-12-31"})).json()
    assert [p["code"] for p in listed["data"]] == ["SOP-SEC-01"]
    assert listed["data"][0]["acknowledged_by_me"] is True

    # Retire -> cannot add versions or acknowledge.
    ret = await admin.post(f"{BASE}/policies/{sop['id']}/retire")
    assert ret.status_code == 200 and ret.json()["status"] == "retired"
    assert (await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")).status_code == 409
