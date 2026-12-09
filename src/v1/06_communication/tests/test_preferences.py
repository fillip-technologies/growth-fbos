import uuid

import pytest

import services.preferences_service as preferences_service
from tests.conftest import OTHER_USER_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b9999")


def _notification(**overrides) -> dict:
    body = {
        "organization_id": str(TEST_ORG_ID),
        "recipient_user_ids": [str(TEST_USER_ID)],
        "event_type": "delivery.task.assigned.v1",
        "title": "Task assigned",
        "body": "TSK-1 · Check logs",
        "action_url": "/tasks/0191f3a2-0000-7000-8000-000000000001",
    }
    body.update(overrides)
    return body


async def _set_preferences(client, items: list[dict], *, org_id: uuid.UUID = TEST_ORG_ID) -> None:
    res = await client.put(
        f"{BASE}/preferences",
        json={"preferences": items},
        headers={"X-Organization-Id": str(org_id)},
    )
    assert res.status_code == 200, res.text


async def _inbox_titles(client) -> list[str]:
    res = await client.get(f"{BASE}/inbox")
    assert res.status_code == 200, res.text
    return [item["title"] for item in res.json()["data"]]


async def test_no_preference_row_sends_by_default(async_client):
    res = await async_client.post("/internal/notifications", json=_notification())
    assert res.status_code == 201
    assert res.json()["recipients"] == 1
    assert await _inbox_titles(async_client) == ["Task assigned"]


async def test_turned_off_channel_skips_recipient(async_client):
    await _set_preferences(
        async_client,
        [{"event_category": "tasks", "channel_type": "in_app", "enabled": False}],
    )

    res = await async_client.post(
        "/internal/notifications",
        json=_notification(recipient_user_ids=[str(TEST_USER_ID), str(OTHER_USER_ID)]),
    )
    assert res.status_code == 201
    assert res.json()["recipients"] == 1
    assert await _inbox_titles(async_client) == []


async def test_all_opted_out_returns_zero_recipients_and_preserves_idempotency(async_client):
    await _set_preferences(
        async_client,
        [{"event_category": "sla", "channel_type": "in_app", "enabled": False}],
    )
    event_id = str(uuid.uuid4())
    payload = _notification(
        event_type="delivery.task.sla_at_risk.v1",
        title="Task at risk",
        source_event_id=event_id,
    )

    first = await async_client.post("/internal/notifications", json=payload)
    assert first.status_code == 201
    assert first.json()["recipients"] == 0

    retry = await async_client.post("/internal/notifications", json=payload)
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert await _inbox_titles(async_client) == []


async def test_other_category_or_other_channel_disabled_does_not_block_in_app(async_client):
    await _set_preferences(
        async_client,
        [
            {"event_category": "tasks", "channel_type": "email", "enabled": False},
            {"event_category": "sla", "channel_type": "in_app", "enabled": False},
        ],
    )

    res = await async_client.post("/internal/notifications", json=_notification())
    assert res.status_code == 201
    assert res.json()["recipients"] == 1
    assert await _inbox_titles(async_client) == ["Task assigned"]


async def test_other_organization_preference_does_not_affect_this_organization(async_client):
    await _set_preferences(
        async_client,
        [{"event_category": "tasks", "channel_type": "in_app", "enabled": False}],
        org_id=OTHER_ORG_ID,
    )

    res = await async_client.post("/internal/notifications", json=_notification())
    assert res.status_code == 201
    assert res.json()["recipients"] == 1
    assert await _inbox_titles(async_client) == ["Task assigned"]


async def test_approvals_and_security_in_app_always_go_out(async_client):
    await _set_preferences(
        async_client,
        [
            {"event_category": "approvals", "channel_type": "in_app", "enabled": False},
            {"event_category": "security", "channel_type": "in_app", "enabled": False},
            {"event_category": "approval.waiting", "channel_type": "in_app", "enabled": False},
            {"event_category": "people.role_change.waiting.v1", "channel_type": "in_app", "enabled": False},
        ],
    )

    for event_type, title in (
        ("approval.waiting", "Waiting for approval"),
        ("people.role_change.waiting.v1", "Role change waiting"),
        ("identity.session.login_succeeded.v1", "New sign-in"),
        ("security.password_changed.v1", "Password changed"),
    ):
        res = await async_client.post(
            "/internal/notifications",
            json=_notification(event_type=event_type, title=title),
        )
        assert res.status_code == 201, event_type
        assert res.json()["recipients"] == 1

    titles = await _inbox_titles(async_client)
    assert set(titles) == {
        "Waiting for approval",
        "Role change waiting",
        "New sign-in",
        "Password changed",
    }


async def test_non_in_app_channels_respect_disabled_preferences_even_for_approvals_and_security(
    async_client, db_session
):
    await _set_preferences(
        async_client,
        [
            {"event_category": "approvals", "channel_type": "email", "enabled": False},
            {"event_category": "security", "channel_type": "email", "enabled": False},
        ],
    )

    assert (
        await preferences_service.filter_enabled_recipients(
            db_session,
            org_id=TEST_ORG_ID,
            user_ids=[TEST_USER_ID, OTHER_USER_ID],
            event_type="approval.waiting",
            channel_type="email",
        )
        == [OTHER_USER_ID]
    )
    assert (
        await preferences_service.filter_enabled_recipients(
            db_session,
            org_id=TEST_ORG_ID,
            user_ids=[TEST_USER_ID],
            event_type="security.alert.v1",
            channel_type="email",
        )
        == []
    )


async def test_exact_event_type_preference_can_disable_or_override_category(async_client):
    await _set_preferences(
        async_client,
        [
            {"event_category": "system", "channel_type": "in_app", "enabled": False},
            {"event_category": "revenue.lead.assigned.v1", "channel_type": "in_app", "enabled": True},
        ],
    )

    lead_res = await async_client.post(
        "/internal/notifications",
        json=_notification(event_type="revenue.lead.assigned.v1", title="Lead assigned"),
    )
    assert lead_res.json()["recipients"] == 1

    other_res = await async_client.post(
        "/internal/notifications",
        json=_notification(event_type="people.interview.assigned.v1", title="Interview"),
    )
    assert other_res.json()["recipients"] == 0
    assert await _inbox_titles(async_client) == ["Lead assigned"]
