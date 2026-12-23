"""The channel worker: claim, send, retry, skip, fallback, suppression, clean-up."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.channel_worker as worker
import services.crypto as crypto
import services.mail_service as mail_service
from channels.base import Recipient
from channels.messaging import FakeProvider
from exceptions import MailSendFailedError, PeopleDirectoryUnavailableError
from models.notification import (
    Delivery,
    DeliveryAttempt,
    InboxItem,
    Notification,
    NotificationChannel,
    NotificationRule,
    NotificationTemplate,
    Suppression,
)
from tests.conftest import OTHER_USER_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
TASK = "delivery.task.assigned.v1"
PROPOSAL = "revenue.proposal.sent.v1"


class FakeContacts:
    def __init__(self, people: dict | None = None, down: bool = False) -> None:
        self.people = people or {}
        self.down = down
        self.asked: list = []

    async def contacts(self, organization_id, user_ids):
        self.asked.append((organization_id, list(user_ids)))
        if self.down:
            raise PeopleDirectoryUnavailableError()
        return {uid: self.people[uid] for uid in user_ids if uid in self.people}


@pytest_asyncio.fixture
async def factory(db_session):
    return async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def mail(monkeypatch):
    """A working mail account, and a recorder for what the mail service is asked to send."""
    sent: list = []

    async def fake_deliver(content, config, from_name, from_address, reply_to=None, **kw):
        sent.append(content)
        return f"<m{len(sent)}>"

    async def public(host):
        return True

    monkeypatch.setattr(mail_service, "deliver", fake_deliver)
    monkeypatch.setattr("services.public_hosts.resolves_to_public", public)
    monkeypatch.setattr(mail_service.settings, "mail_host", "smtp.example.com")
    monkeypatch.setattr(mail_service.settings, "mail_from_address", "noreply@example.com")
    return sent


async def _notification(db, *, created=NOW, event=TASK, title="Task assigned", body="TSK-1", data=None, customer=None, org=TEST_ORG_ID, skipped=None):
    note = Notification(
        organization_id=org, event_type=event, title=title, body=body, data=data, customer=customer, created_at=created,
        skipped_reason=skipped,
    )
    db.add(note)
    await db.flush()
    return note


async def _delivery(db, note, channel, *, user=None, recipient="user", address="", status="pending", **kw):
    row = Delivery(
        notification_id=note.id, user_id=user, recipient_type=recipient, address=address, channel_type=channel,
        status=status, **kw,
    )
    db.add(row)
    await db.flush()
    await db.commit()
    return row


async def _fresh(db, delivery_id):
    db.expire_all()
    return await db.get(Delivery, delivery_id)


async def _attempts(db, delivery_id):
    return list((await db.execute(select(DeliveryAttempt).where(DeliveryAttempt.delivery_id == delivery_id))).scalars().all())


async def _channel(db, channel_type="whatsapp", provider="fake", status="active", org=TEST_ORG_ID):
    row = NotificationChannel(organization_id=org, channel_type=channel_type, provider=provider, sender_identity="FBOS", status=status)
    db.add(row)
    await db.commit()
    return row


async def _fallback(db, event, channel, org=TEST_ORG_ID):
    db.add(NotificationRule(organization_id=org, code=event, event_type=event, template_code=event, recipient_selector={},
                            channel_types="", fallback_channel=channel))
    await db.commit()


STAFF = {TEST_USER_ID: Recipient(type="user", name="Test", email="test@example.com", phone="9876543210")}


async def test_staff_email_is_addressed_from_identity_and_sent(db_session, factory, mail):
    note = await _notification(db_session, data={"x": "1"})
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    contacts = FakeContacts(STAFF)

    assert await worker.send_pending(factory, contacts, NOW) == 1

    done = await _fresh(db_session, row.id)
    assert (done.status, done.address, done.attempts) == ("sent", "test@example.com", 1)
    assert done.sent_at is not None and done.provider_message_id == "<m1>"
    (attempt,) = await _attempts(db_session, row.id)
    assert attempt.success and attempt.attempt_no == 1
    assert mail[0].to == ["test@example.com"] and mail[0].subject == "Task assigned"
    assert contacts.asked == [(TEST_ORG_ID, [TEST_USER_ID])]


async def test_a_claimed_delivery_is_not_sent_twice(db_session, factory, mail):
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    claimed = await worker._claim(factory, NOW)
    assert [j.delivery_id for j in claimed] == [row.id]
    assert (await _fresh(db_session, row.id)).status == "sending"
    # A second worker in the same moment finds nothing; once the lease ends the delivery is taken again.
    assert await worker._claim(factory, NOW + timedelta(minutes=1)) == []
    assert len(await worker._claim(factory, NOW + worker.LEASE + timedelta(seconds=1))) == 1


async def test_in_app_deliveries_are_never_claimed(db_session, factory):
    note = await _notification(db_session)
    await _delivery(db_session, note, "in_app", user=TEST_USER_ID, address=str(TEST_USER_ID), status="delivered")
    assert await worker._claim(factory, NOW) == []


async def test_temporary_failure_backs_off_then_gives_up(db_session, factory, mail, monkeypatch):
    async def boom(*a, **k):
        raise MailSendFailedError("421 try later")

    monkeypatch.setattr(mail_service, "deliver", boom)
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    contacts = FakeContacts(STAFF)

    await worker.send_pending(factory, contacts, NOW)
    first = await _fresh(db_session, row.id)
    assert (first.status, first.attempts) == ("pending", 1)
    assert worker._aware(first.scheduled_at) == NOW + timedelta(seconds=30)

    # Not due yet: nothing is tried.
    await worker.send_pending(factory, contacts, NOW + timedelta(seconds=10))
    assert (await _fresh(db_session, row.id)).attempts == 1

    when = NOW
    for expected in (2, 3, 4, 5, 6, 7, 8):
        when = worker._aware((await _fresh(db_session, row.id)).scheduled_at) + timedelta(seconds=1)
        await worker.send_pending(factory, contacts, when)
        assert (await _fresh(db_session, row.id)).attempts == expected
    last = await _fresh(db_session, row.id)
    assert last.status == "failed" and "421" in last.last_error
    assert len(await _attempts(db_session, row.id)) == 8
    assert [worker.retry_wait(n) for n in (1, 2, 3, 8)] == [
        timedelta(seconds=30), timedelta(seconds=60), timedelta(seconds=120), timedelta(hours=1),
    ]


async def test_permanent_refusal_fails_at_once(db_session, factory, mail, monkeypatch):
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "webhook", user=TEST_USER_ID)
    db_session.add(NotificationChannel(organization_id=TEST_ORG_ID, channel_type="webhook", provider="signed_post",
                                       sender_identity="https://hooks.example.com/x", status="active",
                                       credentials_encrypted=None))
    await db_session.commit()
    # no secret stored: the sender refuses without retrying
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    done = await _fresh(db_session, row.id)
    assert done.status == "failed" and done.attempts == 1


async def test_stale_deliveries_fail_without_sending(db_session, factory, mail):
    note = await _notification(db_session, created=NOW - timedelta(hours=25))
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    done = await _fresh(db_session, row.id)
    assert done.status == "failed" and "Stale" in done.last_error and mail == []
    assert await _attempts(db_session, row.id) == []


async def test_person_without_an_email_is_skipped(db_session, factory, mail):
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=OTHER_USER_ID)  # identity doesn't know them
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    done = await _fresh(db_session, row.id)
    assert (done.status, done.last_error) == ("skipped", "no address") and mail == []


async def test_identity_down_leaves_staff_deliveries_for_later(db_session, factory, mail):
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(down=True), NOW)
    waiting = await _fresh(db_session, row.id)
    assert waiting.status == "pending" and waiting.attempts == 0 and "Identity" in waiting.last_error
    assert worker._aware(waiting.scheduled_at) > NOW
    assert mail == []


async def test_channel_not_set_up_is_skipped(db_session, factory):
    note = await _notification(db_session, customer={"phone": "9876543210"})
    row = await _delivery(db_session, note, "whatsapp", recipient="customer", address="9876543210")
    await worker.send_pending(factory, FakeContacts(), NOW)
    done = await _fresh(db_session, row.id)
    assert (done.status, done.last_error) == ("skipped", "channel not set up")


async def test_disabled_channel_is_not_used(db_session, factory):
    await _channel(db_session, status="disabled")
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "whatsapp", recipient="customer", address="9876543210")
    await worker.send_pending(factory, FakeContacts(), NOW)
    assert (await _fresh(db_session, row.id)).last_error == "channel not set up"


async def test_whatsapp_to_customer_is_normalised_and_sent(db_session, factory):
    FakeProvider.sent.clear()
    await _channel(db_session)
    note = await _notification(db_session, title="Proposal", body="Here it is", customer={"name": "Asha", "phone": "98765 43210"})
    row = await _delivery(db_session, note, "whatsapp", recipient="customer", address="98765 43210")
    assert await worker.send_pending(factory, FakeContacts(), NOW) == 1
    done = await _fresh(db_session, row.id)
    assert (done.status, done.address) == ("sent", "+919876543210")
    assert FakeProvider.sent[0]["to"] == "+919876543210" and FakeProvider.sent[0]["text"] == "Proposal\nHere it is"


@pytest.mark.parametrize("phone", ["12345", "abc", "98765"])
async def test_bad_phone_number_is_skipped_with_that_reason(db_session, factory, phone):
    FakeProvider.sent.clear()
    await _channel(db_session, "sms")
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "sms", recipient="customer", address=phone)
    await worker.send_pending(factory, FakeContacts(), NOW)
    done = await _fresh(db_session, row.id)
    assert (done.status, done.last_error) == ("skipped", "bad phone number")
    assert FakeProvider.sent == [] and await _attempts(db_session, row.id) == []


async def test_suppressed_address_is_skipped(db_session, factory, mail):
    db_session.add(Suppression(organization_id=TEST_ORG_ID, channel_type="email", address="Test@Example.com", reason="bounced"))
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    done = await _fresh(db_session, row.id)
    assert (done.status, done.last_error) == ("skipped", "address suppressed") and mail == []


async def test_suppression_of_another_organization_does_not_apply(db_session, factory, mail):
    db_session.add(Suppression(organization_id=uuid.uuid4(), channel_type="email", address="test@example.com", reason="bounced"))
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    assert (await _fresh(db_session, row.id)).status == "sent"


async def test_skipped_delivery_goes_out_on_the_fallback_channel(db_session, factory, mail):
    await _fallback(db_session, PROPOSAL, "email")
    note = await _notification(db_session, event=PROPOSAL, title="Proposal", customer={"email": "asha@example.com", "name": "Asha"})
    row = await _delivery(db_session, note, "whatsapp", recipient="customer", address="9876543210")  # no WhatsApp set up

    await worker.send_pending(factory, FakeContacts(), NOW)
    assert (await _fresh(db_session, row.id)).status == "skipped"
    fallbacks = list((await db_session.execute(select(Delivery).where(Delivery.fallback_of_id == row.id))).scalars().all())
    assert [(d.channel_type, d.recipient_type, d.status) for d in fallbacks] == [("email", "customer", "pending")]

    await worker.send_pending(factory, FakeContacts(), NOW + timedelta(seconds=1))
    sent = await _fresh(db_session, fallbacks[0].id)
    assert (sent.status, sent.address) == ("sent", "asha@example.com")
    assert mail[0].to == ["asha@example.com"]


async def test_a_fallback_has_no_fallback_of_its_own(db_session, factory):
    await _fallback(db_session, PROPOSAL, "sms")
    note = await _notification(db_session, event=PROPOSAL, customer={"phone": "9876543210"})
    await _delivery(db_session, note, "whatsapp", recipient="customer", address="9876543210")
    await worker.send_pending(factory, FakeContacts(), NOW)  # whatsapp skipped -> sms fallback
    await worker.send_pending(factory, FakeContacts(), NOW + timedelta(seconds=1))  # sms skipped too: no channel
    rows = list((await db_session.execute(select(Delivery))).scalars().all())
    assert sorted(d.channel_type for d in rows) == ["sms", "whatsapp"]


async def test_in_app_fallback_for_a_person_writes_the_inbox(db_session, factory, mail):
    await _fallback(db_session, TASK, "in_app")
    note = await _notification(db_session)
    await _delivery(db_session, note, "email", user=OTHER_USER_ID)  # no email on file
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    items = list((await db_session.execute(select(InboxItem))).scalars().all())
    assert [(i.user_id, i.title) for i in items] == [(OTHER_USER_ID, "Task assigned")]


async def test_template_is_used_with_the_events_variables(db_session, factory, mail):
    db_session.add(
        NotificationTemplate(
            organization_id=TEST_ORG_ID, code=TASK, channel_type="email", locale="en", version_no=1,
            subject="New: {{task_code}}", body="Hi {{customer_name}}, {{task_code}} <b>{{missing}}</b>", status="active",
        )
    )
    note = await _notification(db_session, data={"task_code": "TSK-9"}, customer={"name": "Asha<script>"})
    await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    content = mail[0]
    assert content.subject == "New: TSK-9"
    assert content.text == "Hi Asha<script>, TSK-9 <b></b>"
    assert "<script>" not in content.html and "&lt;script&gt;" in content.html


async def test_highest_template_version_wins(db_session, factory, mail):
    for version, body in ((1, "old"), (2, "new")):
        db_session.add(NotificationTemplate(organization_id=TEST_ORG_ID, code=TASK, channel_type="email", locale="en",
                                            version_no=version, subject="S", body=body, status="active"))
    note = await _notification(db_session)
    await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    assert mail[0].text == "new"


async def test_without_a_template_the_title_and_body_are_used(db_session, factory, mail):
    note = await _notification(db_session, title="Line one\r\nBcc: x@evil.test", body="The body")
    await _delivery(db_session, note, "email", user=TEST_USER_ID)
    await worker.send_pending(factory, FakeContacts(STAFF), NOW)
    assert "\n" not in mail[0].subject and mail[0].text == "The body"


async def test_credentials_are_decrypted_for_the_sender(db_session, factory, monkeypatch):
    monkeypatch.setattr(crypto.settings, "field_encryption_key", "kQ1zVn0cK6m0vS8mWc5W0b5P7y2m0w4s9m8x3b6l1Ck=")
    row = NotificationChannel(organization_id=TEST_ORG_ID, channel_type="webhook", provider="signed_post",
                              sender_identity="https://h.example.com/x", status="active",
                              credentials_encrypted=crypto.dump_json({"secret": "abc"}))
    config = worker._config_from_row(row)
    assert config.credentials == {"secret": "abc"} and config.provider == "signed_post"


# ── clean-up ──────────────────────────────────────────────────────────────────────


async def _customer_of(db, note_id):
    return await db.scalar(select(Notification.customer).where(Notification.id == note_id).execution_options(populate_existing=True))


async def test_customer_details_are_cleared_once_every_delivery_is_final(db_session, factory):
    customer = {"name": "Asha", "email": "asha@example.com"}
    waiting = await _notification(db_session, customer=customer)
    await _delivery(db_session, waiting, "email", recipient="customer", address="asha@example.com", status="pending")
    done = await _notification(db_session, customer=customer)
    await _delivery(db_session, done, "email", recipient="customer", address="asha@example.com", status="sent")
    await _delivery(db_session, done, "whatsapp", recipient="customer", address="x", status="skipped")
    no_deliveries = await _notification(db_session, customer=customer)
    await db_session.commit()

    ids = (waiting.id, done.id, no_deliveries.id)
    cleared, _ = await worker.clean_up(factory, NOW)
    assert cleared == 2
    assert await _customer_of(db_session, ids[0]) == customer
    assert await _customer_of(db_session, ids[1]) is None
    assert await _customer_of(db_session, ids[2]) is None


async def test_customer_details_never_outlast_thirty_days(db_session, factory):
    old = await _notification(db_session, created=NOW - timedelta(days=31), customer={"email": "a@b.co"})
    await _delivery(db_session, old, "email", recipient="customer", address="a@b.co", status="pending")
    young = await _notification(db_session, created=NOW - timedelta(days=29), customer={"email": "a@b.co"})
    await _delivery(db_session, young, "email", recipient="customer", address="a@b.co", status="pending")
    ids = (old.id, young.id)
    await worker.clean_up(factory, NOW)
    assert await _customer_of(db_session, ids[0]) is None
    assert await _customer_of(db_session, ids[1]) == {"email": "a@b.co"}


async def test_old_in_app_rows_are_deleted(db_session, factory):
    old = await _notification(db_session, created=NOW - timedelta(days=91))
    new = await _notification(db_session, created=NOW - timedelta(days=89))
    old_email = await _notification(db_session, created=NOW - timedelta(days=91))
    old_in_app = await _delivery(db_session, old, "in_app", user=TEST_USER_ID, address="u", status="delivered")
    new_in_app = await _delivery(db_session, new, "in_app", user=TEST_USER_ID, address="u", status="delivered")
    old_mail = await _delivery(db_session, old_email, "email", user=TEST_USER_ID, status="sent")
    ids = {"old": old_in_app.id, "new": new_in_app.id, "mail": old_mail.id}
    db_session.add(DeliveryAttempt(delivery_id=ids["old"], attempt_no=1, success=True))
    await db_session.commit()

    _, removed = await worker.clean_up(factory, NOW)

    assert removed == 1
    remaining = set((await db_session.execute(select(Delivery.id))).scalars().all())
    assert ids["old"] not in remaining
    assert {ids["new"], ids["mail"]} <= remaining  # only old in-app rows are dropped
    assert await _attempts(db_session, ids["old"]) == []


async def test_notices_skipped_because_the_event_was_off_or_no_channel_was_chosen_go_after_14_days(db_session, factory):
    old = NOW - timedelta(days=15)
    off = await _notification(db_session, created=old, skipped="event off")
    no_channels = await _notification(db_session, created=old, skipped="no channels chosen")
    no_people = await _notification(db_session, created=old, skipped="no recipients to send to")
    recent = await _notification(db_session, created=NOW - timedelta(days=13), skipped="event off")
    sent = await _notification(db_session, created=old)  # sent normally: not touched here
    await _delivery(db_session, off, "in_app", user=TEST_USER_ID, address="u", status="delivered")
    attempted = await _delivery(db_session, no_channels, "email", user=TEST_USER_ID, status="skipped")
    db_session.add(DeliveryAttempt(delivery_id=attempted.id, attempt_no=1, success=False))
    await db_session.commit()
    keep = {no_people.id, recent.id, sent.id}
    gone = {off.id, no_channels.id}

    await worker.clean_up(factory, NOW)

    db_session.expire_all()
    left = set((await db_session.execute(select(Notification.id))).scalars().all())
    assert left == keep
    assert (await db_session.execute(select(Delivery.id).where(Delivery.notification_id.in_(gone)))).first() is None


async def test_worker_is_off_by_default():
    from config import settings

    assert settings.channel_worker_interval_seconds == 0


async def test_from_intake_to_the_customers_phone(async_client, db_session, factory):
    """Setting -> event -> delivery rows -> worker -> provider, and the contact details are gone afterwards."""
    from dependencies import get_actor
    from main import app
    from services.identity_client import Actor

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="client_admin", name="Admin"
    )
    FakeProvider.sent.clear()
    await _channel(db_session)
    written = await async_client.put(
        f"/api/communication/v1/notification-templates/{PROPOSAL}/whatsapp", json={"body": "{{document_number}} is ready"}
    )
    assert written.status_code == 200, written.text
    put = await async_client.put(
        "/api/communication/v1/notification-settings/" + PROPOSAL,
        json={"enabled": True, "staff_channels": [], "customer_channels": ["whatsapp"], "fallback_channel": "email"},
    )
    assert put.status_code == 200, put.text
    res = await async_client.post(
        "/internal/notifications",
        json={
            "organization_id": str(TEST_ORG_ID), "event_type": PROPOSAL, "title": "Your proposal",
            "body": "See the link", "customer": {"name": "Asha", "phone": "+91 98000 00001"},
            "data": {"document_link": "https://x.example.com/p/1"},
        },
    )
    assert res.status_code == 201 and res.json()["deliveries"] == 1

    assert await worker.send_pending(factory, FakeContacts(), datetime.now(timezone.utc)) == 1
    assert FakeProvider.sent[0]["to"] == "+919800000001"
    await worker.clean_up(factory)
    note = (await db_session.execute(select(Notification).execution_options(populate_existing=True))).scalar_one()
    assert note.customer is None


# ── the server's own SMTP settings are trusted; an organization's account is checked ──────────


@pytest.fixture
def private_server(monkeypatch):
    """Server SMTP settings that point at a private host, and a recorder for what is sent. No host check is faked."""
    sent: list = []

    async def fake_deliver(content, config, from_name, from_address, reply_to=None, **kw):
        sent.append((content, config.host))
        return "<m1>"

    monkeypatch.setattr(mail_service, "deliver", fake_deliver)
    monkeypatch.setattr(mail_service.settings, "mail_host", "10.0.0.5")
    monkeypatch.setattr(mail_service.settings, "mail_from_address", "noreply@example.com")
    return sent


async def test_email_through_the_servers_own_smtp_settings_is_sent_even_on_a_private_host(db_session, factory, private_server):
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    assert await worker.send_pending(factory, FakeContacts(STAFF), NOW) == 1
    assert (await _fresh(db_session, row.id)).status == "sent"
    assert private_server[0][1] == "10.0.0.5"


async def test_an_organizations_own_mail_account_on_a_private_host_is_refused(db_session, factory, private_server, monkeypatch):
    from models.mail import MailAccount

    monkeypatch.setattr(crypto.settings, "field_encryption_key", "kQ1zVn0cK6m0vS8mWc5W0b5P7y2m0w4s9m8x3b6l1Ck=")
    db_session.add(MailAccount(
        organization_id=TEST_ORG_ID, name="Ours", host="192.168.1.20", port=587, encryption="tls", username="u",
        from_name="Ours", from_address="hello@ours.example", status="active", is_default=True, created_by=TEST_USER_ID,
    ))
    await db_session.commit()
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)

    await worker.send_pending(factory, FakeContacts(STAFF), NOW)

    done = await _fresh(db_session, row.id)
    assert done.status == "failed" and "public" in done.last_error
    assert private_server == []  # nothing left for the private host


# ── a claim is held for a whole batch ─────────────────────────────────────────────


async def test_a_claim_stays_held_while_a_batch_is_still_sending(db_session, factory, mail, monkeypatch):
    import asyncio

    release, started = asyncio.Event(), asyncio.Event()
    sent: list = []

    async def slow_deliver(content, config, from_name, from_address, reply_to=None, **kw):
        started.set()
        await release.wait()
        sent.append(content)
        return "<slow>"

    monkeypatch.setattr(mail_service, "deliver", slow_deliver)
    note = await _notification(db_session)
    row = await _delivery(db_session, note, "email", user=TEST_USER_ID)
    contacts = FakeContacts(STAFF)

    first = asyncio.create_task(worker.send_pending(factory, contacts, NOW))
    await asyncio.wait_for(started.wait(), 5)
    assert (await _fresh(db_session, row.id)).status == "sending"

    # A second container starts while the first is mid-send: even a full batch of slow sends later, it finds nothing.
    full_batch_later = NOW + worker.BATCH_SIZE * worker.SEND_TIMEOUT
    assert worker.LEASE > worker.BATCH_SIZE * worker.SEND_TIMEOUT
    assert await worker.send_pending(factory, contacts, full_batch_later) == 0
    assert sent == []

    release.set()
    assert await first == 1
    assert len(sent) == 1 and (await _fresh(db_session, row.id)).status == "sent"
