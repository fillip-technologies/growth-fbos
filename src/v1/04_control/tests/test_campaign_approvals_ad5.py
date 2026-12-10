"""Tests for AD-5 (Control side): revenue.ad_campaign default policy, inbox link, and decision rules."""

import uuid

import pytest

from dependencies import get_actor
from main import app
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_internal_approvals import decide_internal
from tests.test_permissions import BASE

pytestmark = pytest.mark.asyncio


async def test_ad_campaign_approval_policy_and_inbox_link(async_client, fake_identity):
    requester = uuid.uuid4()
    unit_head = uuid.uuid4()
    unit_id = uuid.uuid4()
    campaign_id = uuid.uuid4()
    fake_identity.heads[unit_id] = [unit_head]

    res = await async_client.post(
        f"{BASE}/internal/approvals/requests",
        headers={"Idempotency-Key": f"camp-{uuid.uuid4()}"},
        json={
            "organization_id": str(TEST_ORG_ID),
            "requester_user_id": str(requester),
            "decided_in": "service",
            "subject": {"type": "revenue.ad_campaign", "id": str(campaign_id)},
            "subject_version": "2",
            "request_type": "campaign",
            "title": "Campaign CMP-2026-0001 · Summer Leads: INR 60,000",
            "context": {
                "amount": 60000,
                "budget_amount": 60000,
                "limit_amount": 25000,
                "currency": "INR",
                "unit_id": str(unit_id),
                "no_approve_user_ids": [str(requester)],
            },
        },
    )
    assert res.status_code == 201, res.text
    req = res.json()
    assert req["status"] == "in_progress"

    # Unit head sees the request in Inbox with link to /marketing/campaigns/{id}
    orig = app.dependency_overrides.get(get_actor)
    try:
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=unit_head,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Marketing Lead",
            permissions=frozenset(),
            is_superuser=False,
        )
        inbox_res = await async_client.get(f"{BASE}/approvals/inbox")
        assert inbox_res.status_code == 200, inbox_res.text
        items = [row for row in inbox_res.json()["data"] if row["id"] == req["id"]]
        assert len(items) == 1
        assert items[0]["kind"] == "revenue.ad_campaign"
        assert items[0]["link"] == f"/marketing/campaigns/{campaign_id}"
        assert items[0]["amount"] == 60000
    finally:
        if orig is not None:
            app.dependency_overrides[get_actor] = orig
        else:
            app.dependency_overrides.pop(get_actor, None)

    # Requester cannot self-approve
    refused = await decide_internal(async_client, req, requester, "approve", subject_version="2")
    assert refused.status_code == 403

    # Unit head approves cleanly
    approved = await decide_internal(async_client, req, unit_head, "approve", subject_version="2")
    assert approved.status_code == 200, approved.text
    assert approved.json()["request_completed"] is True
    assert approved.json()["request"]["status"] == "approved"
