"""Tests for AD-5 (Revenue side): ad_campaign_approval_limit, launch/budget-raise approvals, 503 safety, W2 recurring sync & security."""

import uuid

import pytest

from dependencies import get_actor
from exceptions import RevenueServiceError
from main import app
from permissions import CAMPAIGN_MANAGE, CAMPAIGN_READ
from services.identity_client import Actor, Person
from tests.conftest import APPROVER_USER_ID, AS_APPROVER, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def _set_campaign_limit(client, limit):
    current = (await client.get(f"{BASE}/finance-settings")).json()
    res = await client.patch(
        f"{BASE}/finance-settings",
        headers={"If-Match": f'"{current["version"]}"'},
        json={"ad_campaign_approval_limit": limit},
    )
    assert res.status_code == 200, res.text
    return res.json()


async def test_launch_under_limit_and_budget_raise_approval_flow(
    async_client, fake_control, fake_delivery, fake_identity
):
    unit_id = uuid.uuid4()
    fake_identity.allowed = {TEST_USER_ID: "Test Admin"}
    original_people = fake_identity.people

    async def people_with_unit(organization_id, permission, user_id=None):
        found = await original_people(organization_id, permission, user_id)
        return [Person(id=p.id, name=p.name, home_unit_id=unit_id) for p in found]

    fake_identity.people = people_with_unit

    # 1. Configure limit = 25000 in finance settings
    settings = await _set_campaign_limit(async_client, 25000)
    assert settings["ad_campaign_approval_limit"] == 25000.0

    # 2. Campaign within limit launches directly -> live & syncs checklist tasks
    c1 = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Search Always-On",
                "platform": "google",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 20000,
                "owner_user_id": str(TEST_USER_ID),
                "checklist": ["daily_spend_check", "weekly_optimisation"],
            },
        )
    ).json()
    assert c1["status"] == "draft"

    launch_res = await async_client.post(
        f"{BASE}/campaigns/{c1['id']}/launch",
        headers={"If-Match": f'"{c1["version"]}"'},
    )
    assert launch_res.status_code == 200, launch_res.text
    live = launch_res.json()
    assert live["status"] == "live"
    assert live["approved_budget_amount"] == 20000.0
    assert fake_control.raised == []
    assert len(live["recurring_rule_ids"]) == 2
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "active"

    # 3. Raise budget on live campaign over limit -> pending_approval & pauses recurring rules
    raise_res = await async_client.patch(
        f"{BASE}/campaigns/{c1['id']}",
        headers={"If-Match": f'"{live["version"]}"'},
        json={"budget_amount": 40000},
    )
    assert raise_res.status_code == 200, raise_res.text
    pending = raise_res.json()
    assert pending["status"] == "pending_approval"
    assert pending["budget_amount"] == 40000.0
    assert pending["pending_budget_amount"] == 40000.0
    assert pending["approved_budget_amount"] == 20000.0
    assert len(fake_control.raised) == 1
    req = fake_control.raised[0]
    assert req["subject_type"] == "revenue.ad_campaign"
    assert req["request_type"] == "campaign"
    assert req["context"]["amount"] == 40000.0
    assert req["context"]["limit_amount"] == 25000.0
    assert req["context"]["unit_id"] == str(unit_id)
    assert pending["approval_request_id"] == str(req["id"])
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "paused"

    # 4. Approver sends back budget increase -> live campaign restored to approved 20000
    back_res = await async_client.post(
        f"{BASE}/campaigns/{c1['id']}/send-back",
        headers={**AS_APPROVER, "If-Match": f'"{pending["version"]}"'},
        json={"reason": "Too high for this month"},
    )
    assert back_res.status_code == 200, back_res.text
    restored = back_res.json()
    assert restored["status"] == "live"
    assert restored["budget_amount"] == 20000.0
    assert restored["pending_budget_amount"] is None
    assert restored["approval_request_id"] is None
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "active"

    # 5. Control unreachable -> fails closed 503 with zero DB change
    fake_control.down = True
    down_res = await async_client.patch(
        f"{BASE}/campaigns/{c1['id']}",
        headers={"If-Match": f'"{restored["version"]}"'},
        json={"budget_amount": 45000},
    )
    assert down_res.status_code == 503
    fake_control.down = False
    unchanged = (await async_client.get(f"{BASE}/campaigns/{c1['id']}")).json()
    assert unchanged["status"] == "live"
    assert unchanged["budget_amount"] == 20000.0


async def test_over_limit_launch_multistep_approve_and_end_stops_recurring(
    async_client, fake_control, fake_delivery
):
    await _set_campaign_limit(async_client, 15000)

    c = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Big Meta Push",
                "platform": "meta",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 50000,
                "checklist": ["daily_spend_check", "monthly_billing"],
            },
        )
    ).json()

    held_res = await async_client.post(
        f"{BASE}/campaigns/{c['id']}/launch",
        headers={"If-Match": f'"{c["version"]}"'},
    )
    assert held_res.status_code == 200
    held = held_res.json()
    assert held["status"] == "pending_approval"
    assert held["approved_budget_amount"] is None
    assert getattr(fake_delivery, "recurring_syncs", []) == []  # No active tasks while still pending_approval

    # Multi-step approval: first step leaves pending_approval
    fake_control.steps_left = 1
    step1 = await async_client.post(
        f"{BASE}/campaigns/{c['id']}/approve",
        headers={**AS_APPROVER, "If-Match": f'"{held["version"]}"'},
    )
    assert step1.status_code == 200
    assert step1.json()["status"] == "pending_approval"
    assert getattr(fake_delivery, "recurring_syncs", []) == []

    # Final step moves to live & activates checklist recurring tasks
    step2 = await async_client.post(
        f"{BASE}/campaigns/{c['id']}/approve",
        headers={"X-Test-User-Id": str(uuid.uuid4()), "If-Match": f'"{step1.json()["version"]}"'},
    )
    assert step2.status_code == 200, step2.text
    live = step2.json()
    assert live["status"] == "live"
    assert live["approved_budget_amount"] == 50000.0
    assert len(live["recurring_rule_ids"]) == 2
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "active"

    # Ending campaign stops recurring tasks permanently
    ended = (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/end",
            headers={"If-Match": f'"{live["version"]}"'},
        )
    ).json()
    assert ended["status"] == "ended"
    assert ended["recurring_rule_ids"] == []
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "ended"


async def test_draft_send_back_permissions_and_tenant_isolation(async_client, fake_control):
    await _set_campaign_limit(async_client, 5000)
    c = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={"name": "Draft Over Limit", "platform": "linkedin", "budget_amount": 12000},
        )
    ).json()
    held = (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/launch",
            headers={"If-Match": f'"{c["version"]}"'},
        )
    ).json()
    assert held["status"] == "pending_approval"

    # Send back returns draft when never approved
    back = (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/send-back",
            headers={**AS_APPROVER, "If-Match": f'"{held["version"]}"'},
            json={"reason": "Cut budget"},
        )
    ).json()
    assert back["status"] == "draft"
    assert back["approved_budget_amount"] is None

    # Relaunch to pending_approval and verify permissions & isolation
    held2 = (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/launch",
            headers={"If-Match": f'"{back["version"]}"'},
        )
    ).json()

    # Cross-org gets 404
    other_org = str(uuid.uuid4())
    assert (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/approve",
            headers={"X-Organization-Id": other_org, "If-Match": f'"{held2["version"]}"'},
        )
    ).status_code == 404
    assert (
        await async_client.post(
            f"{BASE}/campaigns/{c['id']}/launch",
            headers={"X-Organization-Id": other_org, "If-Match": f'"{held2["version"]}"'},
        )
    ).status_code == 404

    orig = app.dependency_overrides[get_actor]
    try:
        # Read-only cannot launch, gets 403
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=APPROVER_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Reader",
            is_superuser=False,
            permissions=frozenset({CAMPAIGN_READ}),
        )
        assert (
            await async_client.post(
                f"{BASE}/campaigns/{c['id']}/launch",
                headers={"If-Match": f'"{held2["version"]}"'},
            )
        ).status_code == 403

        # Control self-approval/not-allowed refusal is relayed as 403
        fake_control.refuse = RevenueServiceError(403, "SELF_APPROVAL_NOT_ALLOWED", "Cannot self approve")
        assert (
            await async_client.post(
                f"{BASE}/campaigns/{c['id']}/approve",
                headers={"If-Match": f'"{held2["version"]}"'},
            )
        ).status_code == 403
        fake_control.refuse = None

        # User without CAMPAIGN_READ gets 403 even on /approve
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=APPROVER_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="NoCamp",
            is_superuser=False,
            permissions=frozenset(),
        )
        assert (
            await async_client.post(
                f"{BASE}/campaigns/{c['id']}/approve",
                headers={"If-Match": f'"{held2["version"]}"'},
            )
        ).status_code == 403
    finally:
        app.dependency_overrides[get_actor] = orig
