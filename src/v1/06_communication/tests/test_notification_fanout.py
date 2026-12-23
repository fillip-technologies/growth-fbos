"""Event intake and fan-out: the organization's setting decides channels, preferences only switch channels off."""
import uuid

import pytest
from sqlalchemy import select

from dependencies import get_actor, get_identity_client
from main import app
from models.notification import Delivery, InboxItem, Notification
from services.identity_client import Actor
from tests.conftest import OTHER_USER_ID, TEST_ORG_ID, TEST_USER_ID
from tests.test_preferences import OTHER_ORG_ID, _inbox_titles, _notification, _set_preferences

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
TASK = "delivery.task.assigned.v1"
PROPOSAL = "revenue.proposal.sent.v1"
BOTH_USERS = [str(TEST_USER_ID), str(OTHER_USER_ID)]
CUSTOMER = {"name": "Asha Rao", "email": "asha@example.com", "phone": "+919800000001"}


async def _configure(client, event_type, *, staff=(), customer=(), enabled=True, locked=False, org=TEST_ORG_ID):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=org, user_type="client_admin", name="Admin"
    )
    for channel in customer:  # a customer channel needs the organization's own words first
        written = await client.put(
            f"{BASE}/notification-templates/{event_type}/{channel}", json={"subject": "Hello", "body": "{{document_number}} is ready"}
        )
        assert written.status_code == 200, written.text
    res = await client.put(
        f"{BASE}/notification-settings/{event_type}",
        json={"enabled": enabled, "staff_channels": list(staff), "customer_channels": list(customer), "locked": locked},
    )
    assert res.status_code == 200, res.text


async def _post(client, **overrides):
    res = await client.post("/internal/notifications", json=_notification(**overrides))
    assert res.status_code in (200, 201), res.text
    return res.json()


async def _deliveries(db, channel=None, recipient_type=None):
    query = select(Delivery)
    if channel:
        query = query.where(Delivery.channel_type == channel)
    if recipient_type:
        query = query.where(Delivery.recipient_type == recipient_type)
    return list((await db.execute(query)).scalars().all())


async def test_old_caller_default_is_in_app_with_a_delivered_row(async_client, db_session):
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["recipients"] == 2 and body["deliveries"] == 2 and body["skipped_reason"] is None
    rows = await _deliveries(db_session)
    assert {(d.channel_type, d.status, d.recipient_type) for d in rows} == {("in_app", "delivered", "user")}
    note = (await db_session.execute(select(Notification))).scalar_one()
    assert note.title == "Task assigned" and note.skipped_reason is None


async def test_in_app_switched_off_sends_no_inbox_item(async_client, db_session):
    await _configure(async_client, TASK, staff=["email"])
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["recipients"] == 0
    assert await _inbox_titles(async_client) == []
    assert (await db_session.execute(select(InboxItem))).first() is None


async def test_email_only_makes_one_pending_delivery_per_user(async_client, db_session):
    await _configure(async_client, TASK, staff=["email"])
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["deliveries"] == 2
    rows = await _deliveries(db_session)
    assert {d.channel_type for d in rows} == {"email"}
    assert {d.status for d in rows} == {"pending"}
    assert {d.user_id for d in rows} == {TEST_USER_ID, OTHER_USER_ID}


async def test_in_app_and_email_together(async_client, db_session):
    await _configure(async_client, TASK, staff=["in_app", "email"])
    body = await _post(async_client, recipient_user_ids=[str(TEST_USER_ID)])
    assert body["recipients"] == 1 and body["deliveries"] == 2
    assert await _inbox_titles(async_client) == ["Task assigned"]


async def test_suggested_recipients_join_the_named_ones_once(async_client):
    body = await _post(
        async_client, recipient_user_ids=[str(TEST_USER_ID)], suggested_recipient_ids=BOTH_USERS
    )
    assert body["recipients"] == 2


async def test_whatsapp_to_the_customer(async_client, db_session):
    await _configure(async_client, PROPOSAL, customer=["whatsapp"])
    body = await _post(
        async_client, event_type=PROPOSAL, recipient_user_ids=[], customer=CUSTOMER, data={"document_link": "https://x/p"}
    )
    assert body["deliveries"] == 1 and body["recipients"] == 0
    (row,) = await _deliveries(db_session)
    assert (row.channel_type, row.recipient_type, row.address, row.status) == (
        "whatsapp", "customer", "+919800000001", "pending",
    )
    assert row.user_id is None
    note = (await db_session.execute(select(Notification))).scalar_one()
    assert note.data == {"document_link": "https://x/p"}
    assert note.customer["email"] == "asha@example.com"


async def test_customer_without_the_needed_address_is_a_skipped_delivery(async_client, db_session):
    await _configure(async_client, PROPOSAL, customer=["whatsapp"])
    await _post(async_client, event_type=PROPOSAL, recipient_user_ids=[], customer={"email": "asha@example.com"})
    (row,) = await _deliveries(db_session)
    assert row.status == "skipped"
    assert "phone" in row.last_error


async def test_proposal_default_sends_nothing_to_the_customer_because_the_email_is_sent_elsewhere(async_client, db_session):
    # The Send email window sends the email itself; switching email on here would send it twice.
    body = await _post(async_client, event_type=PROPOSAL, recipient_user_ids=[], customer=CUSTOMER)
    assert body["skipped_reason"] == "no channels chosen"
    assert await _deliveries(db_session) == []


async def test_user_can_switch_a_channel_off_for_themselves(async_client, db_session):
    await _configure(async_client, TASK, staff=["in_app", "email"])
    await _set_preferences(async_client, [{"event_category": "tasks", "channel_type": "email", "enabled": False}])
    await _post(async_client, recipient_user_ids=BOTH_USERS)
    email = await _deliveries(db_session, "email")
    # TEST_USER_ID is the caller of _set_preferences, so only they opted out.
    assert {d.user_id for d in email} == {OTHER_USER_ID}
    assert len(await _deliveries(db_session, "in_app")) == 2


async def test_a_preference_cannot_add_a_channel(async_client, db_session):
    await _set_preferences(async_client, [{"event_category": "tasks", "channel_type": "email", "enabled": True}])
    await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert await _deliveries(db_session, "email") == []


async def test_locked_event_ignores_opt_out_on_every_channel(async_client, db_session):
    await _configure(async_client, TASK, staff=["in_app", "email"], locked=True)
    await _set_preferences(
        async_client,
        [
            {"event_category": "tasks", "channel_type": "email", "enabled": False},
            {"event_category": "tasks", "channel_type": "in_app", "enabled": False},
        ],
    )
    body = await _post(async_client, recipient_user_ids=[str(TEST_USER_ID)])
    assert body["recipients"] == 1
    assert len(await _deliveries(db_session, "email")) == 1


async def test_event_off_is_recorded_as_skipped(async_client, db_session):
    await _configure(async_client, TASK, staff=["in_app", "email"], enabled=False)
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["skipped_reason"] == "event off" and body["recipients"] == 0 and body["deliveries"] == 0
    note = (await db_session.execute(select(Notification))).scalar_one()
    assert note.skipped_reason == "event off"
    assert await _deliveries(db_session) == []
    assert await _inbox_titles(async_client) == []


async def test_enabled_with_no_channels_is_a_different_skip(async_client):
    await _configure(async_client, TASK, staff=[], enabled=True)
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["skipped_reason"] == "no channels chosen"


async def test_customer_channels_but_no_customer_on_the_event(async_client):
    await _configure(async_client, PROPOSAL, customer=["whatsapp"])
    body = await _post(async_client, event_type=PROPOSAL, recipient_user_ids=[str(TEST_USER_ID)])
    assert body["skipped_reason"] == "no recipients to send to"


async def test_same_source_event_creates_nothing_new(async_client, db_session):
    await _configure(async_client, TASK, staff=["in_app", "email"])
    source = str(uuid.uuid4())
    first = await async_client.post("/internal/notifications", json=_notification(source_event_id=source))
    assert first.status_code == 201
    second = await async_client.post("/internal/notifications", json=_notification(source_event_id=source))
    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(await _deliveries(db_session)) == 2
    assert len((await db_session.execute(select(Notification))).scalars().all()) == 1


async def test_skipped_event_is_idempotent_too(async_client):
    await _configure(async_client, TASK, enabled=False)
    source = str(uuid.uuid4())
    first = await async_client.post("/internal/notifications", json=_notification(source_event_id=source))
    second = await async_client.post("/internal/notifications", json=_notification(source_event_id=source))
    assert second.status_code == 200 and second.json()["skipped_reason"] == "event off"
    assert first.json()["id"] == second.json()["id"]


async def test_another_organizations_setting_is_not_used(async_client, db_session):
    await _configure(async_client, TASK, staff=["email"], org=OTHER_ORG_ID)
    body = await _post(async_client, recipient_user_ids=[str(TEST_USER_ID)])
    assert body["recipients"] == 1  # this organization still has the default
    assert await _deliveries(db_session, "email") == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"recipient_user_ids": []},
        {"recipient_user_ids": [str(TEST_USER_ID)], "data": {"x": {"nested": 1}}},
        {"recipient_user_ids": [str(TEST_USER_ID)], "customer": {"email": "not-an-email"}},
        {"recipient_user_ids": [str(TEST_USER_ID)], "data": {"k": "v" * 2001}},
    ],
)
async def test_bad_intake_is_refused(async_client, overrides):
    res = await async_client.post("/internal/notifications", json=_notification(**overrides))
    assert res.status_code == 422


async def test_settings_refuse_in_app_for_the_customer(async_client):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="client_admin", name="Admin"
    )
    res = await async_client.put(
        f"{BASE}/notification-settings/{PROPOSAL}",
        json={"enabled": True, "staff_channels": [], "customer_channels": ["in_app"]},
    )
    assert res.status_code == 422


# ── recipients by role ────────────────────────────────────────────────────────────

THIRD_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000000003")


async def _recipients_of(db_session):
    return sorted(str(i.user_id) for i in (await db_session.execute(select(InboxItem))).scalars().all())


async def _set_roles(client, event_type, roles, **kw):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="client_admin", name="Admin"
    )
    res = await client.put(
        f"{BASE}/notification-settings/{event_type}",
        json={"enabled": True, "staff_channels": ["in_app"], "recipients": roles, **kw},
    )
    assert res.status_code == 200, res.text


def _by_role(**roles):
    return {role: [str(u) for u in users] for role, users in roles.items()}


async def test_only_the_roles_the_setting_lists_are_sent(async_client, db_session):
    await _set_roles(async_client, TASK, ["assignee"])
    body = await _post(
        async_client, recipient_user_ids=[],
        recipients_by_role=_by_role(assignee=[TEST_USER_ID], watchers=[OTHER_USER_ID], reviewer=[THIRD_USER_ID]),
    )
    assert body["recipients"] == 1
    assert await _recipients_of(db_session) == [str(TEST_USER_ID)]


async def test_removing_a_role_from_the_setting_stops_it(async_client, db_session):
    roles = _by_role(assignee=[TEST_USER_ID], watchers=[OTHER_USER_ID])
    await _set_roles(async_client, TASK, ["assignee", "watchers"])
    assert (await _post(async_client, recipient_user_ids=[], recipients_by_role=roles))["recipients"] == 2

    await _set_roles(async_client, TASK, ["assignee"])
    assert (await _post(async_client, recipient_user_ids=[], recipients_by_role=roles))["recipients"] == 1
    all_items = (await db_session.execute(select(InboxItem.user_id))).scalars().all()
    assert sorted(map(str, all_items)) == sorted([str(TEST_USER_ID), str(OTHER_USER_ID), str(TEST_USER_ID)])


async def test_picking_a_role_adds_people_the_default_did_not_send(async_client):
    # By default delivery.task.assigned goes to the assignee only.
    roles = _by_role(assignee=[TEST_USER_ID], watchers=[OTHER_USER_ID])
    assert (await _post(async_client, recipient_user_ids=[], recipients_by_role=roles))["recipients"] == 1
    await _set_roles(async_client, TASK, ["assignee", "watchers"])
    assert (await _post(async_client, recipient_user_ids=[], recipients_by_role=roles))["recipients"] == 2


async def test_recipient_user_ids_are_always_sent_and_nobody_twice(async_client, db_session):
    await _set_roles(async_client, TASK, [])
    body = await _post(
        async_client, recipient_user_ids=[str(THIRD_USER_ID)],
        recipients_by_role=_by_role(assignee=[THIRD_USER_ID, TEST_USER_ID], watchers=[TEST_USER_ID]),
    )
    assert body["recipients"] == 1 and await _recipients_of(db_session) == [str(THIRD_USER_ID)]
    await _set_roles(async_client, TASK, ["assignee", "watchers"])
    again = await _post(
        async_client, recipient_user_ids=[str(THIRD_USER_ID)],
        recipients_by_role=_by_role(assignee=[THIRD_USER_ID, TEST_USER_ID], watchers=[TEST_USER_ID]),
    )
    assert again["recipients"] == 2


async def test_old_caller_without_roles_is_unchanged(async_client):
    body = await _post(async_client, recipient_user_ids=BOTH_USERS)
    assert body["recipients"] == 2
    await _set_roles(async_client, TASK, [])  # even with no role chosen, the named people are still told
    assert (await _post(async_client, recipient_user_ids=BOTH_USERS))["recipients"] == 2


async def test_roles_on_an_event_nobody_catalogued_send_nothing_by_role(async_client):
    body = await _post(
        async_client, event_type="legacy.thing.v1", recipient_user_ids=[],
        recipients_by_role=_by_role(assignee=[TEST_USER_ID]),
    )
    assert body["recipients"] == 0 and body["skipped_reason"] == "no recipients to send to"


async def test_no_people_and_no_roles_at_all_is_refused(async_client):
    res = await async_client.post("/internal/notifications", json=_notification(recipient_user_ids=[], recipients_by_role={}))
    assert res.status_code == 422


@pytest.mark.parametrize("roles", [{"Bad Role": ["0191f3a2-0015-7015-8093-000000218f0d"]}, {f"r{i}": [] for i in range(21)}])
async def test_bad_roles_are_refused(async_client, roles):
    res = await async_client.post(
        "/internal/notifications", json=_notification(recipient_user_ids=[str(TEST_USER_ID)], recipients_by_role=roles)
    )
    assert res.status_code == 422


# ── the admins role (communication asks identity itself) ───────────────────────────

DEAL_WON = "revenue.opportunity.won.v1"
ADMIN_ID = uuid.UUID("0191f3a2-0015-7015-8093-0000000000a1")


def _identity_names(admins):
    from tests.conftest import FakeIdentity

    fake = FakeIdentity(admins)
    app.dependency_overrides[get_identity_client] = lambda: fake
    return fake


async def test_deal_won_reaches_the_admins_the_producer_never_names(async_client, db_session):
    identity = _identity_names([ADMIN_ID, OTHER_USER_ID])
    await _set_roles(async_client, DEAL_WON, ["owner", "admins"])
    body = await _post(
        async_client, event_type=DEAL_WON, recipient_user_ids=[], recipients_by_role=_by_role(owner=[TEST_USER_ID])
    )
    assert body["recipients"] == 3
    assert await _recipients_of(db_session) == sorted(map(str, [ADMIN_ID, OTHER_USER_ID, TEST_USER_ID]))
    assert identity.asked == [TEST_ORG_ID]


async def test_an_admin_who_is_also_the_owner_is_told_once(async_client, db_session):
    _identity_names([TEST_USER_ID, ADMIN_ID])
    await _set_roles(async_client, DEAL_WON, ["owner", "admins"])
    body = await _post(
        async_client, event_type=DEAL_WON, recipient_user_ids=[], recipients_by_role=_by_role(owner=[TEST_USER_ID])
    )
    assert body["recipients"] == 2


async def test_the_admin_who_did_it_is_left_out(async_client, db_session):
    _identity_names([TEST_USER_ID, ADMIN_ID])
    await _set_roles(async_client, DEAL_WON, ["owner", "admins"])
    body = await _post(
        async_client, event_type=DEAL_WON, recipient_user_ids=[], actor_user_id=str(TEST_USER_ID),
        recipients_by_role={"owner": []},  # the owner acted, so the producer named nobody
    )
    assert body["recipients"] == 1 and await _recipients_of(db_session) == [str(ADMIN_ID)]


async def test_identity_is_not_asked_when_the_setting_leaves_admins_out_or_the_event_is_off(async_client, db_session):
    identity = _identity_names([ADMIN_ID])
    await _set_roles(async_client, DEAL_WON, ["owner"])
    await _post(async_client, event_type=DEAL_WON, recipient_user_ids=[], recipients_by_role=_by_role(owner=[TEST_USER_ID]))
    await _set_roles(async_client, DEAL_WON, ["owner", "admins"])
    res = await async_client.put(
        f"{BASE}/notification-settings/{DEAL_WON}", json={"enabled": False, "recipients": ["owner", "admins"]}
    )
    assert res.status_code == 200, res.text
    await _post(async_client, event_type=DEAL_WON, recipient_user_ids=[], recipients_by_role=_by_role(owner=[TEST_USER_ID]))
    assert identity.asked == []


async def test_one_source_event_is_one_notice_so_repeated_failed_sign_ins_in_an_hour_make_one(async_client, db_session):
    hour_one, hour_two = str(uuid.uuid4()), str(uuid.uuid4())
    await _set_roles(async_client, "identity.session.login_failed.v1", ["affected_user"])
    for source in (hour_one, hour_one, hour_one, hour_two):
        await _post(async_client, event_type="identity.session.login_failed.v1", recipient_user_ids=[str(TEST_USER_ID)], source_event_id=source)
    notices = (await db_session.execute(select(Notification))).scalars().all()
    assert sorted(n.source_event_id for n in notices) == sorted([uuid.UUID(hour_one), uuid.UUID(hour_two)])
    assert len(await _recipients_of(db_session)) == 2
