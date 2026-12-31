"""Organization notification settings: defaults, saves, who may save, audit, and the lock."""
import uuid

import pytest

import permissions
import services.notification_settings as notification_settings
from dependencies import get_actor
from main import app
from services.audit_client import audit_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_preferences import OTHER_ORG_ID, _inbox_titles, _notification, _set_preferences

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
URL = f"{BASE}/notification-settings"
TASK = "delivery.task.assigned.v1"
SAVE = {"enabled": True, "staff_channels": ["in_app", "email"], "customer_channels": [], "recipients": ["assignee"]}


def _act_as(user_type: str, *, perms: frozenset = frozenset(), org=TEST_ORG_ID) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=org, user_type=user_type, name="Someone", permissions=perms
    )


@pytest.fixture
def audit_log(monkeypatch):
    calls = []
    monkeypatch.setattr(audit_client, "record", lambda org, **event: calls.append((org, event)))
    return calls


async def _find(client, code):
    res = await client.get(URL)
    assert res.status_code == 200, res.text
    for module in res.json()["modules"]:
        for event in module["events"]:
            if event["code"] == code:
                return event
    raise AssertionError(code)


async def test_defaults_when_no_row(async_client):
    _act_as("client_admin")
    task = await _find(async_client, TASK)
    assert task["setting"]["is_default"] is True
    assert task["setting"]["staff_channels"] == ["in_app"]
    created = await _find(async_client, "delivery.task.created.v1")
    assert created["setting"]["staff_channels"] == []
    approval = await _find(async_client, "approval.waiting")
    assert approval["setting"]["locked"] is True


async def test_every_catalog_event_is_listed(async_client):
    from services.event_catalog import catalog_codes

    _act_as("client_admin")
    res = await async_client.get(URL)
    listed = {e["code"] for m in res.json()["modules"] for e in m["events"]}
    assert listed == set(catalog_codes())


async def test_saved_setting_is_used_at_once(async_client, db_session):
    _act_as("client_admin")
    res = await async_client.put(f"{URL}/{TASK}", json=SAVE)
    assert res.status_code == 200, res.text
    assert res.json()["is_default"] is False

    effective = await notification_settings.effective_setting(db_session, TEST_ORG_ID, TASK)
    assert effective.staff_channels == ("in_app", "email")
    assert effective.recipients == ("assignee",)
    assert (await _find(async_client, TASK))["setting"]["staff_channels"] == ["in_app", "email"]

    again = await async_client.put(f"{URL}/{TASK}", json={**SAVE, "staff_channels": ["email"]})
    assert again.json()["staff_channels"] == ["email"]
    effective = await notification_settings.effective_setting(db_session, TEST_ORG_ID, TASK)
    assert effective.staff_channels == ("email",)


async def test_settings_are_per_organization(async_client, db_session):
    _act_as("client_admin")
    await async_client.put(f"{URL}/{TASK}", json={**SAVE, "staff_channels": ["email"]})
    other = await notification_settings.effective_setting(db_session, OTHER_ORG_ID, TASK)
    assert other.is_default and other.staff_channels == ("in_app",)
    _act_as("client_admin", org=OTHER_ORG_ID)
    assert (await _find(async_client, TASK))["setting"]["is_default"] is True


async def test_bulk_save_is_all_or_nothing(async_client):
    _act_as("client_admin")
    good = {"event_type": TASK, **SAVE}
    bad = {"event_type": "no.such.event", **SAVE}
    res = await async_client.put(URL, json={"items": [good, bad]})
    assert res.status_code == 404
    assert (await _find(async_client, TASK))["setting"]["is_default"] is True

    ok = await async_client.put(URL, json={"items": [good, {"event_type": "delivery.task.done.v1", **SAVE}]})
    assert ok.status_code == 200, ok.text
    assert (await _find(async_client, TASK))["setting"]["is_default"] is False
    assert (await _find(async_client, "delivery.task.done.v1"))["setting"]["is_default"] is False


async def _write_message(client, event_type, channel):
    res = await client.put(f"{BASE}/notification-templates/{event_type}/{channel}", json={"body": "{{document_number}} is ready"})
    assert res.status_code == 200, res.text


async def test_validation(async_client):
    _act_as("client_admin")
    staff_only = await async_client.put(f"{URL}/{TASK}", json={**SAVE, "customer_channels": ["email"]})
    assert staff_only.status_code == 422
    bad_channel = await async_client.put(f"{URL}/{TASK}", json={**SAVE, "staff_channels": ["E-mail!"]})
    assert bad_channel.status_code == 422
    duplicate = await async_client.put(URL, json={"items": [{"event_type": TASK, **SAVE}, {"event_type": TASK, **SAVE}]})
    assert duplicate.status_code == 422
    await _write_message(async_client, "revenue.proposal.sent.v1", "whatsapp")
    customer_ok = await async_client.put(
        f"{URL}/revenue.proposal.sent.v1", json={**SAVE, "recipients": ["owner"], "customer_channels": ["whatsapp"], "fallback_channel": "email"}
    )
    assert customer_ok.status_code == 200, customer_ok.text


async def test_employee_is_refused(async_client):
    for method, url, body in (
        ("GET", URL, None),
        ("PUT", f"{URL}/{TASK}", SAVE),
        ("PUT", URL, {"items": [{"event_type": TASK, **SAVE}]}),
    ):
        res = await async_client.request(method, url, json=body)
        assert res.status_code == 403, (method, url)
        assert res.json()["detail"]["code"] == "PERMISSION_DENIED"


async def test_permission_holder_may_save(async_client):
    _act_as("employee", perms=frozenset({permissions.NOTIFICATION_MANAGE}))
    res = await async_client.put(f"{URL}/{TASK}", json=SAVE)
    assert res.status_code == 200, res.text


async def test_save_writes_audit_entry_with_old_and_new(async_client, audit_log):
    _act_as("client_admin")
    await async_client.put(f"{URL}/{TASK}", json=SAVE)
    assert len(audit_log) == 1
    org, event = audit_log[0]
    assert org == TEST_ORG_ID
    assert event["event_type"] == "communication.notification_setting.changed"
    assert event["subject_label"] == TASK
    assert event["actor_id"] == TEST_USER_ID
    assert ("staff_channels", ["in_app"], ["in_app", "email"]) in event["changes"]

    # Saving the same thing again changes nothing, so nothing is recorded.
    await async_client.put(f"{URL}/{TASK}", json=SAVE)
    assert len(audit_log) == 1


async def test_locked_event_ignores_user_opt_out_until_admin_unlocks(async_client):
    await _set_preferences(async_client, [{"event_category": "approval.waiting", "channel_type": "in_app", "enabled": False}])
    sent = _notification(event_type="approval.waiting", title="Waiting")
    assert (await async_client.post("/internal/notifications", json=sent)).json()["recipients"] == 1

    _act_as("client_admin")
    saved = {**SAVE, "staff_channels": ["in_app"], "recipients": ["approvers"], "locked": False}
    assert (await async_client.put(f"{URL}/approval.waiting", json=saved)).status_code == 200
    sent2 = _notification(event_type="approval.waiting", title="Waiting again")
    assert (await async_client.post("/internal/notifications", json=sent2)).json()["recipients"] == 0
    assert await _inbox_titles(async_client) == ["Waiting"]


async def test_unlisted_security_events_stay_locked(async_client):
    await _set_preferences(async_client, [{"event_category": "security", "channel_type": "in_app", "enabled": False}])
    sent = _notification(event_type="security.password_changed.v1", title="Password changed")
    assert (await async_client.post("/internal/notifications", json=sent)).json()["recipients"] == 1


async def test_one_legacy_rule_per_event(async_client):
    _act_as("client_admin")
    rule = {
        "code": "r1", "event_type": TASK, "template_code": "t", "recipient_selector": {}, "channel_types": ["in_app"],
    }
    assert (await async_client.post(f"{BASE}/notification-rules", json=rule)).status_code == 201
    again = await async_client.post(f"{BASE}/notification-rules", json={**rule, "code": "r2"})
    assert again.status_code == 409


async def test_identity_catalog_lists_the_permission():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "01_identity" / "services" / "permission_catalog.py").read_text()
    assert f'"{permissions.NOTIFICATION_MANAGE}"' in source


async def test_each_event_lists_the_recipients_it_can_have(async_client):
    _act_as("client_admin")
    task = await _find(async_client, TASK)
    assert {"assignee", "reviewer", "requester", "admins"} <= set(task["available_recipients"])
    approval = await _find(async_client, "approval.waiting")
    assert approval["available_recipients"] == ["approvers", "admins"]
    catalog = (await async_client.get(f"{BASE}/notification-catalog")).json()
    listed = {e["code"]: e for m in catalog["modules"] for e in m["events"]}
    assert listed[TASK]["available_recipients"] == task["available_recipients"]


async def test_a_recipient_the_event_never_sends_is_refused(async_client):
    _act_as("client_admin")
    res = await async_client.put(f"{URL}/approval.waiting", json={**SAVE, "recipients": ["approvers", "assignee"]})
    assert res.status_code == 422, res.text
    assert "assignee" in res.text
    assert (await _find(async_client, "approval.waiting"))["setting"]["is_default"] is True
    ok = await async_client.put(f"{URL}/approval.waiting", json={**SAVE, "recipients": ["approvers", "admins"]})
    assert ok.status_code == 200, ok.text


async def test_customer_stays_a_valid_default_on_a_customer_event(async_client):
    _act_as("client_admin")
    event = await _find(async_client, "revenue.quotation.sent.v1")
    assert "customer" in event["setting"]["recipients"]
    res = await async_client.put(f"{URL}/revenue.quotation.sent.v1", json={**SAVE, "recipients": event["setting"]["recipients"]})
    assert res.status_code == 200, res.text
    # a staff-only event has no customer to name
    bad = await async_client.put(f"{URL}/{TASK}", json={**SAVE, "recipients": ["customer"]})
    assert bad.status_code == 422


def _mine(body: dict) -> dict:
    return {c["category"]: c for c in body["categories"]}


async def test_my_notifications_needs_no_permission(async_client):
    _act_as("employee")
    res = await async_client.get(f"{URL}/mine")
    assert res.status_code == 200, res.text
    mine = _mine(res.json())
    assert mine["tasks"]["channels"] == ["in_app"] and mine["tasks"]["locked"] is False
    assert mine["approvals"]["locked"] is True
    assert mine["security"]["locked"] is True
    # the same person cannot read or change the organization's settings
    assert (await async_client.get(URL)).status_code == 403


async def test_my_notifications_follow_the_organizations_settings(async_client):
    _act_as("client_admin")
    await async_client.put(f"{URL}/{TASK}", json={**SAVE, "staff_channels": ["in_app", "email", "sms"]})
    for code in ("delivery.task.review_requested.v1", "delivery.task.sent_back.v1", "delivery.task.done.v1",
                 "delivery.task.cancelled.v1", "delivery.task.held.v1", "delivery.task.resumed.v1",
                 "delivery.task.commented.v1",
                 "delivery.task.requested.v1", "delivery.task.unassigned_place.v1", "delivery.handover.requested.v1"):
        await async_client.put(f"{URL}/{code}", json={**SAVE, "enabled": False, "staff_channels": ["in_app"]})
    _act_as("employee")
    mine = _mine((await async_client.get(f"{URL}/mine")).json())
    # sms is not set up for this organization, so it is not offered; email is the built-in sender when configured
    assert "sms" not in mine["tasks"]["channels"]
    assert mine["tasks"]["channels"][0] == "in_app"


async def test_a_locked_event_that_is_switched_off_does_not_lock_its_kind(async_client):
    _act_as("client_admin")
    from services.event_catalog import CATALOG
    from services.preferences_service import resolve_event_category

    approvals = [e for e in CATALOG if resolve_event_category(e.code) == "approvals"]
    assert len(approvals) >= 3
    for event in approvals[:-1]:
        await async_client.put(f"{URL}/{event.code}", json={**SAVE, "recipients": [], "enabled": False, "locked": True})
    _act_as("employee")
    assert _mine((await async_client.get(f"{URL}/mine")).json())["approvals"]["locked"] is True  # one is still on
    _act_as("client_admin")
    last = approvals[-1]
    await async_client.put(f"{URL}/{last.code}", json={**SAVE, "recipients": [], "enabled": False, "locked": True})
    _act_as("employee")
    assert "approvals" not in _mine((await async_client.get(f"{URL}/mine")).json())


PROPOSAL = "revenue.proposal.sent.v1"


async def test_email_cannot_be_a_customer_channel_where_the_send_window_emails(async_client):
    _act_as("client_admin")
    for code in (PROPOSAL, "revenue.quotation.sent.v1", "revenue.contract.sent.v1"):
        event = await _find(async_client, code)
        assert event["blocked_customer_channels"] == ["email"]
        assert event["setting"]["customer_channels"] == []  # and it is no longer the default
        await _write_message(async_client, code, "email")
        res = await async_client.put(f"{URL}/{code}", json={**SAVE, "recipients": ["owner"], "customer_channels": ["email"]})
        assert res.status_code == 422, res.text
        assert "The Send email window already emails the customer" in res.text
    assert (await _find(async_client, TASK))["blocked_customer_channels"] == []


async def test_a_customer_channel_needs_the_organizations_own_message(async_client):
    _act_as("client_admin")
    save = {**SAVE, "recipients": ["owner"], "customer_channels": ["whatsapp"]}
    refused = await async_client.put(f"{URL}/{PROPOSAL}", json=save)
    assert refused.status_code == 422, refused.text
    assert "Write the customer's message first" in refused.text
    # the same for a save of several events: all or none
    many = await async_client.put(URL, json={"items": [{"event_type": TASK, **SAVE}, {"event_type": PROPOSAL, **save}]})
    assert many.status_code == 422
    assert (await _find(async_client, TASK))["setting"]["is_default"] is True
    await _write_message(async_client, PROPOSAL, "whatsapp")
    assert (await async_client.put(f"{URL}/{PROPOSAL}", json=save)).status_code == 200
    # another channel still has no message
    other = await async_client.put(f"{URL}/{PROPOSAL}", json={**save, "customer_channels": ["whatsapp", "sms"]})
    assert other.status_code == 422 and "sms" in other.text
    # saving without any customer channel never asks for one
    assert (await async_client.put(f"{URL}/{PROPOSAL}", json={**SAVE, "recipients": ["owner"]})).status_code == 200


async def test_events_nothing_raises_cannot_be_set_up(async_client):
    _act_as("client_admin")
    for code in ("finance.invoice.issued.v1", "finance.invoice.overdue.v1", "finance.payment.received.v1"):
        event = await _find(async_client, code)
        assert event["raised"] is False and event["customer_raised"] is False
        assert event["setting"]["customer_channels"] == []
        res = await async_client.put(f"{URL}/{code}", json={**SAVE, "recipients": ["owner"]})
        assert res.status_code == 422 and "Not available yet" in res.text
    bulk = await async_client.put(URL, json={"items": [{"event_type": TASK, **SAVE}, {"event_type": "finance.invoice.issued.v1", **SAVE, "recipients": ["owner"]}]})
    assert bulk.status_code == 422
    assert (await _find(async_client, TASK))["setting"]["is_default"] is True


async def test_meetings_tell_staff_but_not_yet_the_customer(async_client):
    _act_as("client_admin")
    code = "management.meeting.scheduled.v1"
    event = await _find(async_client, code)
    assert event["raised"] is True and event["customer_raised"] is False
    assert event["setting"]["customer_channels"] == []
    written = await async_client.put(f"{BASE}/notification-templates/{code}/whatsapp", json={"body": "{{meeting_title}}"})
    assert written.status_code == 200, written.text
    res = await async_client.put(f"{URL}/{code}", json={**SAVE, "recipients": ["affected_user"], "customer_channels": ["whatsapp"]})
    assert res.status_code == 422 and "Not available yet" in res.text
    assert (await async_client.put(f"{URL}/{code}", json={**SAVE, "recipients": ["affected_user"]})).status_code == 200
