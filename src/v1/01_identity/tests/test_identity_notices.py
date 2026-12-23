"""What identity raises for communication: event, people by role, the values for a template, and no secrets."""
import uuid

import pytest

from services import access_audit, identity_notices, notification_client
from services.access_control import Actor
from services.event_publisher import event_publisher
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

ADMIN, TARGET = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
def notices(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(
        notification_client.notification_client, "notify",
        lambda organization_id, recipient_ids, **kw: sent.append({"organization_id": organization_id, "recipient_ids": list(recipient_ids), **kw}),
    )
    return sent


def _actor() -> Actor:
    return Actor(user_id=ADMIN, organization_id=TEST_ORG_ID, user_type="client_admin", name="Alex Admin")


async def test_an_invitation_goes_to_the_admins_without_the_invitation_token(notices):
    await event_publisher.publish("identity.user.invited.v1", {
        "user_id": str(TARGET), "organization_id": str(TEST_ORG_ID), "email": "new@example.com", "name": "New Person",
        "invited_by_name": "Alex Admin", "actor_id": str(ADMIN), "invitation_token": "SECRET-TOKEN",
    })
    [note] = notices
    assert note["event_type"] == "identity.user.invited.v1" and note["recipient_ids"] == []
    assert note["roles"] == {"affected_user": [], "admins": []} and note["send_if_nobody_named"] is True
    assert note["skip_user_id"] == ADMIN
    assert note["data"]["user_email"] == "new@example.com" and note["data"]["actor_name"] == "Alex Admin"
    assert "SECRET-TOKEN" not in repr(note)


async def test_account_security_events_name_the_user_they_are_about(notices):
    for event, extra in (
        ("identity.password.changed.v1", {}),
        ("identity.session.revoked.v1", {"revoked_by": str(ADMIN)}),
        ("identity.session.login_failed.v1", {"ip_address": "203.0.113.9", "reason": "INVALID_CREDENTIALS", "email": "a@b.co"}),
        ("identity.mfa.reset.v1", {"reset_by": str(ADMIN)}),
    ):
        await event_publisher.publish(event, {"user_id": str(TARGET), "organization_id": str(TEST_ORG_ID), **extra})
    assert [n["event_type"] for n in notices] == [
        "identity.password.changed.v1", "identity.session.revoked.v1", "identity.session.login_failed.v1", "identity.mfa.reset.v1",
    ]
    assert all(n["roles"]["affected_user"] == [TARGET] for n in notices)
    assert notices[2]["data"]["ip_address"] == "203.0.113.9"
    assert notices[1]["skip_user_id"] == ADMIN  # the admin who ended the session is not told about it
    assert notices[0]["skip_user_id"] is None


async def test_a_person_ending_their_own_session_is_still_told(notices):
    await event_publisher.publish(
        "identity.session.revoked.v1", {"user_id": str(TARGET), "organization_id": str(TEST_ORG_ID), "revoked_by": str(TARGET)}
    )
    assert notices[0]["skip_user_id"] is None and notices[0]["roles"]["affected_user"] == [TARGET]


async def test_events_without_an_organization_or_a_person_tell_nobody_and_other_events_are_ignored(notices):
    await event_publisher.publish("identity.session.login_failed.v1", {"email": "nobody@example.com", "ip_address": "1.2.3.4"})
    await event_publisher.publish("identity.password.changed.v1", {"user_id": str(TARGET), "organization_id": None})
    await event_publisher.publish("identity.session.login_succeeded.v1", {"user_id": str(TARGET), "organization_id": str(TEST_ORG_ID)})
    assert notices == []


async def test_access_changes_are_raised_with_what_was_added_and_removed(notices):
    actor = _actor()
    role_id = uuid.uuid4()
    access_audit.role_created(actor, role_id, "sales", "Sales", ["leads.read"])
    access_audit.role_permissions_changed(actor, TEST_ORG_ID, role_id, "Sales (sales)", ["a", "b"], ["b", "c"])
    access_audit.role_granted(actor, TARGET, "sales", None, ["leads.read"])
    access_audit.role_revoked(actor, TARGET, "sales", ["leads.read"], "Moved teams")
    access_audit.permissions_replaced(actor, TEST_ORG_ID, TARGET, "New Person", ["x"], ["y"], "Review", roles=None)

    assert [n["event_type"] for n in notices] == [
        "identity.role.created.v1", "identity.role.permissions_changed.v1", "identity.role.granted.v1",
        "identity.role.revoked.v1", "identity.user.permissions_changed.v1",
    ]
    assert notices[1]["data"]["added"] == "c" and notices[1]["data"]["removed"] == "a"
    assert notices[2]["roles"]["affected_user"] == [TARGET] and notices[2]["roles"]["admins"] == []
    assert notices[3]["data"]["reason"] == "Moved teams"
    assert notices[0]["roles"]["affected_user"] == []  # a new role is about no one in particular
    assert all(n["skip_user_id"] == ADMIN and n["data"]["actor_name"] == "Alex Admin" for n in notices)
    assert notices[4]["data"]["added"] == "x" and notices[4]["data"]["removed"] == "y"


async def test_failed_sign_ins_of_one_person_in_one_hour_share_one_source_event(notices, monkeypatch):
    from datetime import datetime, timezone

    clock = {"now": datetime(2026, 12, 22, 10, 5, tzinfo=timezone.utc)}
    monkeypatch.setattr(identity_notices, "_now", lambda: clock["now"])
    failed = {"user_id": str(TARGET), "organization_id": str(TEST_ORG_ID), "reason": "INVALID_CREDENTIALS"}
    for minute in (5, 20, 59):
        clock["now"] = clock["now"].replace(minute=minute)
        await event_publisher.publish("identity.session.login_failed.v1", failed)
    clock["now"] = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    await event_publisher.publish("identity.session.login_failed.v1", failed)
    await event_publisher.publish("identity.session.login_failed.v1", {**failed, "user_id": str(uuid.uuid4())})

    ids = [n["source_event_id"] for n in notices]
    assert len(set(ids[:3])) == 1 and ids[3] != ids[0] and ids[4] != ids[3]  # one per person per hour
    # other events are not de-duplicated
    await event_publisher.publish("identity.password.changed.v1", {"user_id": str(TARGET), "organization_id": str(TEST_ORG_ID)})
    assert notices[-1]["source_event_id"] is None
