"""Tests for Mail Controller accounts, assignments, SMTP test/send, audit log, and internal endpoints."""

import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import smtplib
from typing import Optional
import uuid

from cryptography.fernet import Fernet
from fastapi import Header
import httpx
import pytest
from sqlalchemy import select

from config import settings
from dependencies import get_actor, get_identity_client
from exceptions import PeopleDirectoryUnavailableError
from main import app
from models.mail import MailAccount, MailAccountAccess, MailMessage
import permissions
import services.crypto as crypto
from services.identity_client import Actor, IdentityClient, PEOPLE_NAMES_PATH, PEOPLE_PATH, Person
import services.mail_service as mail_service
import services.public_hosts as public_hosts
from tests.conftest import OTHER_USER_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")
THIRD_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000000003")


class FakeIdentityDirectory:
    def __init__(self) -> None:
        self.active_people: list[Person] = [
            Person(id=TEST_USER_ID, name="Alice Admin"),
            Person(id=OTHER_USER_ID, name="Bob Member"),
            Person(id=THIRD_USER_ID, name="Charlie Viewer"),
        ]
        self.extra_people: list[Person] = []
        self.has_more: bool = False

    async def people(
        self,
        organization_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[Person], bool]:
        pool = self.active_people if user_id is None else [*self.active_people, *self.extra_people]
        if user_id is not None:
            return [p for p in pool if p.id == user_id], False
        return list(self.active_people), self.has_more

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        known = {p.id: p.name for p in [*self.active_people, *self.extra_people]}
        return {uid: known[uid] for uid in user_ids if uid in known}


class MailEnv:
    def __init__(self, directory: FakeIdentityDirectory) -> None:
        self.directory = directory
        self.sent: list[tuple[EmailMessage, list[str], mail_service.SmtpConfig]] = []
        self.tested: list[mail_service.SmtpConfig] = []
        self.deliver_error: Optional[Exception] = None
        self.test_error: Optional[Exception] = None
        self.resolves_public: bool = True


@pytest.fixture
def mail_env(monkeypatch: pytest.MonkeyPatch) -> MailEnv:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "field_encryption_key", key)
    crypto._fernet_for.cache_clear()

    directory = FakeIdentityDirectory()
    env = MailEnv(directory)

    def fake_deliver(msg: EmailMessage, recipients: list[str], config: mail_service.SmtpConfig) -> None:
        if env.deliver_error is not None:
            raise env.deliver_error
        env.sent.append((msg, recipients, config))

    def fake_test_connection(config: mail_service.SmtpConfig) -> None:
        if env.test_error is not None:
            raise env.test_error
        env.tested.append(config)

    async def fake_resolves_to_public(host: str) -> bool:
        return env.resolves_public and public_hosts.looks_public(host)

    monkeypatch.setattr(mail_service, "_deliver", fake_deliver)
    monkeypatch.setattr(mail_service, "_test_connection", fake_test_connection)
    monkeypatch.setattr(public_hosts, "resolves_to_public", fake_resolves_to_public)
    app.dependency_overrides[get_identity_client] = lambda: directory
    return env


def _act_as(
    *perms: str,
    user_id: uuid.UUID = TEST_USER_ID,
    org_id: uuid.UUID = TEST_ORG_ID,
    is_superuser: bool = False,
    name: str = "Test Actor",
) -> None:
    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
    ) -> Actor:
        return Actor(
            user_id=user_id,
            organization_id=x_organization_id or org_id,
            user_type="client_admin" if is_superuser else "employee",
            name=name,
            is_superuser=is_superuser,
            permissions=frozenset(perms),
        )

    app.dependency_overrides[get_actor] = override_get_actor


def _account_payload(**overrides) -> dict:
    payload = {
        "name": "Sales SMTP",
        "description": "Primary outbound sales mailbox",
        "host": "smtp.example.com",
        "port": 587,
        "encryption": "tls",
        "username": "sales@example.com",
        "password": "super-secret-smtp-password",
        "from_name": "Acme Sales",
        "from_address": "sales@example.com",
        "reply_to": "reply@example.com",
        "is_default": False,
        "user_ids": [],
    }
    payload.update(overrides)
    return payload


async def test_1_create_encrypts_password_and_never_exposes_it(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    res = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["has_password"] is True
    assert "password" not in body
    assert "password_encrypted" not in body
    assert "super-secret-smtp-password" not in res.text

    account = (await db_session.execute(select(MailAccount).where(MailAccount.id == uuid.UUID(body["id"])))).scalar_one()
    assert account.password_encrypted is not None
    assert account.password_encrypted != "super-secret-smtp-password"
    assert crypto.decrypt(account.password_encrypted) == "super-secret-smtp-password"


async def test_2_create_without_encryption_key_fails_closed(async_client, db_session, mail_env, monkeypatch):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    monkeypatch.setattr(settings, "field_encryption_key", "")
    res = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"
    assert (await db_session.execute(select(MailAccount))).scalars().all() == []


async def test_3_ssrf_hosts_and_disallowed_ports_are_refused(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    for bad_host in ("localhost", "10.0.0.5", "identity", "smtp.internal"):
        res = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(host=bad_host))
        assert res.status_code == 422, (bad_host, res.text)
        assert res.json()["detail"]["code"] == "MAIL_HOST_NOT_ALLOWED"

    res = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(port=22))
    assert res.status_code == 422


async def test_4_encryption_none_with_password_is_refused(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    res = await async_client.post(
        f"{BASE}/mail-accounts",
        json=_account_payload(encryption="none", username="u", password="secret"),
    )
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert res.json()["detail"]["meta"]["errors"][0]["field"] == "encryption"


async def test_5_crlf_header_injection_is_refused(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE, permissions.MAIL_SEND)
    bad_acc = await async_client.post(
        f"{BASE}/mail-accounts",
        json=_account_payload(from_name="Acme\r\nBcc: evil@example.com"),
    )
    assert bad_acc.status_code == 422

    acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())).json()
    bad_mail = await async_client.post(
        f"{BASE}/mails",
        json={
            "mail_account_id": acc["id"],
            "to": ["buyer@client.example"],
            "subject": "Hello\nBcc: evil@example.com",
            "text": "Hi",
        },
    )
    assert bad_mail.status_code == 422

    for bad_attachment in (
        {"file_name": "quote\r\nBcc: evil@example.com.pdf", "mime_type": "application/pdf"},
        {"file_name": "quote.pdf", "mime_type": "application/pdf\nX-Injected: 1"},
    ):
        bad_attach_mail = await async_client.post(
            f"{BASE}/mails",
            json={
                "mail_account_id": acc["id"],
                "to": ["buyer@client.example"],
                "subject": "Hello",
                "text": "Hi",
                "attachments": [{**bad_attachment, "content_base64": base64.b64encode(b"ok").decode()}],
            },
        )
        assert bad_attach_mail.status_code == 422
    assert mail_env.sent == []


async def test_6_duplicate_name_rejected_in_same_org_but_allowed_in_other_org(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    first = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Primary"))
    assert first.status_code == 201

    dup = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Primary"))
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "MAIL_ACCOUNT_NAME_TAKEN"

    _act_as(permissions.MAIL_ACCOUNT_MANAGE, org_id=OTHER_ORG_ID)
    other = await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Primary"))
    assert other.status_code == 201


async def test_7_default_account_uniqueness_and_pause_rules(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc1 = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="A1", is_default=True))).json()
    assert acc1["is_default"] is True

    acc2 = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="A2", is_default=True))).json()
    assert acc2["is_default"] is True
    assert (await async_client.get(f"{BASE}/mail-accounts/{acc1['id']}")).json()["is_default"] is False

    paused = (await async_client.patch(f"{BASE}/mail-accounts/{acc2['id']}", json={"status": "paused"})).json()
    assert paused["status"] == "paused"
    assert paused["is_default"] is False

    bad_default = await async_client.patch(f"{BASE}/mail-accounts/{acc2['id']}", json={"is_default": True})
    assert bad_default.status_code == 422
    assert bad_default.json()["detail"]["meta"]["errors"][0]["field"] == "is_default"


async def test_8_patch_password_keep_clear_and_replace(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())).json()
    acc_id = uuid.UUID(acc["id"])

    # Absent -> keep
    keep = await async_client.patch(f"{BASE}/mail-accounts/{acc['id']}", json={"description": "Updated"})
    assert keep.status_code == 200 and keep.json()["has_password"] is True
    row = (await db_session.execute(select(MailAccount).where(MailAccount.id == acc_id))).scalar_one()
    assert crypto.decrypt(row.password_encrypted) == "super-secret-smtp-password"

    # Replace
    replaced = await async_client.patch(f"{BASE}/mail-accounts/{acc['id']}", json={"password": "new-secret-password"})
    assert replaced.status_code == 200 and replaced.json()["has_password"] is True
    await db_session.refresh(row)
    assert crypto.decrypt(row.password_encrypted) == "new-secret-password"

    # Clear with null
    cleared = await async_client.patch(f"{BASE}/mail-accounts/{acc['id']}", json={"password": None})
    assert cleared.status_code == 200 and cleared.json()["has_password"] is False
    await db_session.refresh(row)
    assert row.password_encrypted is None


async def test_9_put_users_validates_and_replaces(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (
        await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(user_ids=[str(OTHER_USER_ID)]))
    ).json()

    unknown_id = str(uuid.uuid4())
    bad = await async_client.put(
        f"{BASE}/mail-accounts/{acc['id']}/users",
        json={"user_ids": [str(TEST_USER_ID), unknown_id]},
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["meta"]["errors"][0]["field"] == "user_ids"
    assert unknown_id in bad.json()["detail"]["meta"]["errors"][0]["message"]

    # Existing rows untouched after 422
    current = (await async_client.get(f"{BASE}/mail-accounts/{acc['id']}")).json()
    assert [u["id"] for u in current["users"]] == [str(OTHER_USER_ID)]

    # Valid replace
    replaced = await async_client.put(
        f"{BASE}/mail-accounts/{acc['id']}/users",
        json={"user_ids": [str(THIRD_USER_ID), str(TEST_USER_ID), str(THIRD_USER_ID)]},
    )
    assert replaced.status_code == 200
    assert [u["id"] for u in replaced.json()["users"]] == [str(THIRD_USER_ID), str(TEST_USER_ID)]


async def test_10_mine_filters_by_assignment_status_and_manage_permission(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    a_assigned = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Assigned", user_ids=[str(OTHER_USER_ID)]),
        )
    ).json()
    a_paused = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Paused", user_ids=[str(OTHER_USER_ID)]),
        )
    ).json()
    await async_client.patch(f"{BASE}/mail-accounts/{a_paused['id']}", json={"status": "paused"})
    a_unassigned = (
        await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Unassigned", is_default=True))
    ).json()

    # The company's default comes first, then the accounts assigned to them; paused ones never.
    _act_as(permissions.MAIL_SEND, user_id=OTHER_USER_ID, name="Bob Member")
    mine = (await async_client.get(f"{BASE}/mail-accounts/mine")).json()["data"]
    assert [a["id"] for a in mine] == [a_unassigned["id"], a_assigned["id"]]

    # Someone with no assignment still has the default, and may send from it.
    _act_as(permissions.MAIL_SEND, user_id=THIRD_USER_ID, name="Charlie")
    only_default = (await async_client.get(f"{BASE}/mail-accounts/mine")).json()["data"]
    assert [a["id"] for a in only_default] == [a_unassigned["id"]]
    sent = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": a_unassigned["id"], "to": ["r@example.com"], "subject": "Hi", "text": "Body"},
    )
    assert sent.status_code == 201, sent.json()

    _act_as(permissions.MAIL_SEND, permissions.MAIL_ACCOUNT_MANAGE, user_id=OTHER_USER_ID, name="Admin Bob")
    admin_mine = (await async_client.get(f"{BASE}/mail-accounts/mine")).json()["data"]
    assert [a["id"] for a in admin_mine] == [a_unassigned["id"], a_assigned["id"]]


async def test_11_post_mails_permissions_status_org_and_html(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Team Box", user_ids=[str(OTHER_USER_ID)]),
        )
    ).json()
    paused = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Paused Box"))).json()
    await async_client.patch(f"{BASE}/mail-accounts/{paused['id']}", json={"status": "paused"})

    _act_as(permissions.MAIL_ACCOUNT_MANAGE, org_id=OTHER_ORG_ID)
    other_org_acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload(name="Other Org"))).json()

    # Unassigned employee -> 403 MAIL_ACCOUNT_NOT_ASSIGNED
    _act_as(permissions.MAIL_SEND, user_id=THIRD_USER_ID, name="Charlie")
    denied = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": acc["id"], "to": ["r@example.com"], "subject": "Hi", "text": "Body"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "MAIL_ACCOUNT_NOT_ASSIGNED"

    # Paused account -> 422
    paused_res = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": paused["id"], "to": ["r@example.com"], "subject": "Hi", "text": "Body"},
    )
    assert paused_res.status_code == 422
    assert paused_res.json()["detail"]["code"] == "MAIL_ACCOUNT_PAUSED"

    # Other org account -> 404
    other_res = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": other_org_acc["id"], "to": ["r@example.com"], "subject": "Hi", "text": "Body"},
    )
    assert other_res.status_code == 404

    # Assigned user -> 201 and HTML generated from text
    _act_as(permissions.MAIL_SEND, user_id=OTHER_USER_ID, name="Bob Member")
    sent = await async_client.post(
        f"{BASE}/mails",
        json={
            "mail_account_id": acc["id"],
            "to": ["r@example.com"],
            "subject": "Welcome",
            "text": "First paragraph\n\nSecond <line>",
        },
    )
    assert sent.status_code == 201, sent.text
    detail = sent.json()
    assert detail["status"] == "sent"
    assert detail["source"] == "compose"
    assert "<p " in detail["body_html"]
    assert "Second &lt;line&gt;" in detail["body_html"]

    # MANAGE holder not explicitly assigned -> 201
    _act_as(permissions.MAIL_SEND, permissions.MAIL_ACCOUNT_MANAGE, user_id=THIRD_USER_ID, name="Charlie Admin")
    admin_sent = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": acc["id"], "to": ["r@example.com"], "subject": "Admin", "text": "Hello"},
    )
    assert admin_sent.status_code == 201


async def test_12_attachments_over_15mb_rejected_without_calling_deliver(async_client, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE, permissions.MAIL_SEND)
    acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())).json()
    oversized = base64.b64encode(b"x" * (15 * 1024 * 1024 + 1)).decode("ascii")
    res = await async_client.post(
        f"{BASE}/mails",
        json={
            "mail_account_id": acc["id"],
            "to": ["r@example.com"],
            "subject": "Big file",
            "text": "See attached",
            "attachments": [{"file_name": "big.bin", "mime_type": "application/octet-stream", "content_base64": oversized}],
        },
    )
    assert res.status_code == 422
    assert res.json()["detail"]["meta"]["errors"][0]["code"] == "too_large"
    assert mail_env.sent == []


async def test_13_smtp_failure_returns_502_and_persists_failed_row(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE, permissions.MAIL_SEND)
    acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())).json()
    mail_env.deliver_error = smtplib.SMTPRecipientsRefused({"r@example.com": (550, b"5.1.1 user unknown")})

    res = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": acc["id"], "to": ["r@example.com"], "subject": "Fail me", "text": "Hi"},
    )
    assert res.status_code == 502
    assert res.json()["detail"]["code"] == "MAIL_SEND_FAILED"

    row = (await db_session.execute(select(MailMessage))).scalar_one()
    assert row.status == "failed"
    assert row.error_message is not None and "550" in row.error_message


async def test_14_and_15_list_and_get_mails_scopes_ordering_and_pagination(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(user_ids=[str(OTHER_USER_ID), str(THIRD_USER_ID)]),
        )
    ).json()

    _act_as(permissions.MAIL_SEND, user_id=OTHER_USER_ID, name="Bob Member")
    bob1 = (
        await async_client.post(
            f"{BASE}/mails",
            json={"mail_account_id": acc["id"], "to": ["a@example.com"], "subject": "Bob 1", "text": "One"},
        )
    ).json()
    _act_as(permissions.MAIL_SEND, user_id=THIRD_USER_ID, name="Charlie")
    charlie1 = (
        await async_client.post(
            f"{BASE}/mails",
            json={"mail_account_id": acc["id"], "to": ["b@example.com"], "subject": "Charlie 1", "text": "Two"},
        )
    ).json()
    _act_as(permissions.MAIL_SEND, user_id=OTHER_USER_ID, name="Bob Member")
    bob2 = (
        await async_client.post(
            f"{BASE}/mails",
            json={"mail_account_id": acc["id"], "to": ["c@example.com"], "subject": "Bob 2", "text": "Three"},
        )
    ).json()

    # Make timestamps strictly ordered so newest-first assertion is deterministic.
    t0 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    for idx, mid in enumerate((bob1["id"], charlie1["id"], bob2["id"])):
        row = (await db_session.execute(select(MailMessage).where(MailMessage.id == uuid.UUID(mid)))).scalar_one()
        row.sent_at = t0 + timedelta(minutes=idx)
    await db_session.commit()

    # scope=mine shows only Bob's mail; scope=all refused without LOG_READ or MANAGE
    mine = (await async_client.get(f"{BASE}/mails?scope=mine")).json()
    assert [m["subject"] for m in mine["data"]] == ["Bob 2", "Bob 1"]
    assert "body_text" not in mine["data"][0]

    denied_all = await async_client.get(f"{BASE}/mails?scope=all")
    assert denied_all.status_code == 403

    # Test 15: GET /mails/{id} of another user's mail without LOG_READ -> 404
    assert (await async_client.get(f"{BASE}/mails/{charlie1['id']}")).status_code == 404

    # With LOG_READ -> sees everyone's mail newest first, and page= gives total
    _act_as(permissions.MAIL_LOG_READ, user_id=TEST_USER_ID, name="Log Reader")
    page1 = (await async_client.get(f"{BASE}/mails?scope=all&limit=2&page=1")).json()
    assert [m["subject"] for m in page1["data"]] == ["Bob 2", "Charlie 1"]
    assert page1["page"]["total"] == 3
    assert page1["page"]["has_more"] is True

    page2 = (await async_client.get(f"{BASE}/mails?scope=all&limit=2&page=2")).json()
    assert [m["subject"] for m in page2["data"]] == ["Bob 1"]
    assert page2["page"]["has_more"] is False

    fetched = await async_client.get(f"{BASE}/mails/{charlie1['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["sent_by_name"] == "Charlie Viewer"

    # Cursor paging also walks newest-first without duplicates.
    cursor_page1 = (await async_client.get(f"{BASE}/mails?scope=all&limit=2")).json()
    assert [m["subject"] for m in cursor_page1["data"]] == ["Bob 2", "Charlie 1"]
    assert cursor_page1["page"]["has_more"] is True and cursor_page1["page"]["total"] is None
    cursor_page2 = (
        await async_client.get(f"{BASE}/mails?scope=all&limit=2&cursor={cursor_page1['page']['next_cursor']}")
    ).json()
    assert [m["subject"] for m in cursor_page2["data"]] == ["Bob 1"]
    assert cursor_page2["page"]["has_more"] is False


async def test_16_delete_account_clears_access_and_preserves_logs(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE, permissions.MAIL_SEND)
    acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(user_ids=[str(OTHER_USER_ID)]),
        )
    ).json()
    sent = (
        await async_client.post(
            f"{BASE}/mails",
            json={"mail_account_id": acc["id"], "to": ["a@example.com"], "subject": "Keep log", "text": "Saved"},
        )
    ).json()

    deleted = await async_client.delete(f"{BASE}/mail-accounts/{acc['id']}")
    assert deleted.status_code == 204
    assert (await db_session.execute(select(MailAccountAccess))).scalars().all() == []

    msg = (await db_session.execute(select(MailMessage).where(MailMessage.id == uuid.UUID(sent["id"])))).scalar_one()
    assert msg.mail_account_id is None


async def test_17_test_endpoint_success_and_failure_without_exposing_password(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (await async_client.post(f"{BASE}/mail-accounts", json=_account_payload())).json()
    acc_id = uuid.UUID(acc["id"])

    ok_res = await async_client.post(f"{BASE}/mail-accounts/{acc['id']}/test")
    assert ok_res.status_code == 200
    assert ok_res.json()["ok"] is True and ok_res.json()["error"] is None

    row = (await db_session.execute(select(MailAccount).where(MailAccount.id == acc_id))).scalar_one()
    assert row.last_test_ok is True

    mail_env.test_error = smtplib.SMTPAuthenticationError(535, b"Auth failed super-secret-smtp-password")
    fail_res = await async_client.post(f"{BASE}/mail-accounts/{acc['id']}/test", json={})
    assert fail_res.status_code == 200
    fail_body = fail_res.json()
    assert fail_body["ok"] is False
    assert "super-secret-smtp-password" not in (fail_body["error"] or "")

    await db_session.refresh(row)
    assert row.last_test_ok is False
    assert "super-secret-smtp-password" not in (row.last_test_error or "")

    # With `to`, sends a test email and records MailMessage with source="test"
    mail_env.test_error = None
    send_test = await async_client.post(f"{BASE}/mail-accounts/{acc['id']}/test", json={"to": "check@example.com"})
    assert send_test.status_code == 200 and send_test.json()["ok"] is True
    log_row = (await db_session.execute(select(MailMessage))).scalar_one()
    assert log_row.source == "test" and log_row.status == "sent"


async def test_18_internal_endpoints_with_org_and_accounts(async_client, db_session, mail_env, monkeypatch):
    monkeypatch.setattr(settings, "mail_host", "smtp.env.example")
    monkeypatch.setattr(settings, "mail_from_address", "noreply@env.example")
    monkeypatch.setattr(settings, "mail_from_name", "Env Sender")

    # mail_account_id without organization_id -> 422
    bad = await async_client.post(
        "/internal/emails",
        json={
            "to": ["u@example.com"],
            "subject": "Bad",
            "text": "Hi",
            "mail_account_id": str(uuid.uuid4()),
        },
    )
    assert bad.status_code == 422

    # With organization_id and no accounts -> email-sender never reports .env and internal email is refused
    empty_sender = await async_client.get(
        "/internal/email-sender",
        params={"organization_id": str(TEST_ORG_ID), "user_id": str(OTHER_USER_ID), "can_use_any": False},
    )
    assert empty_sender.status_code == 200
    assert empty_sender.json() == {
        "address": None,
        "name": "",
        "enabled": False,
        "accounts": [],
        "default_account_id": None,
    }

    no_default_res = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "user_id": str(OTHER_USER_ID),
            "source": "revenue.quotation",
            "to": ["buyer@example.com"],
            "subject": "Quote 1",
            "text": "Plain",
            "html": "<p>Rich</p>",
        },
    )
    assert no_default_res.status_code == 422
    assert no_default_res.json()["detail"]["code"] == "MAIL_ACCOUNT_REQUIRED"
    assert mail_env.sent == []
    assert (await db_session.execute(select(MailMessage))).scalars().all() == []

    # Create default account and a second assigned-only account
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    default_acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Default", is_default=True, host="smtp.default.example"),
        )
    ).json()
    assigned_acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(
                name="Assigned",
                host="smtp.assigned.example",
                user_ids=[str(OTHER_USER_ID)],
            ),
        )
    ).json()
    other_acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Restricted", host="smtp.restricted.example"),
        )
    ).json()

    # email-sender with organization_id lists usable accounts + default
    sender_res = await async_client.get(
        "/internal/email-sender",
        params={"organization_id": str(TEST_ORG_ID), "user_id": str(OTHER_USER_ID), "can_use_any": False},
    )
    assert sender_res.status_code == 200
    sbody = sender_res.json()
    assert sbody["default_account_id"] == default_acc["id"]
    assert {a["id"] for a in sbody["accounts"]} == {default_acc["id"], assigned_acc["id"]}

    # With organization_id and no mail_account_id -> uses org default
    default_sent = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "user_id": str(THIRD_USER_ID),
            "source": "revenue.contract",
            "to": ["buyer@example.com"],
            "subject": "Contract",
            "text": "Signed",
        },
    )
    assert default_sent.status_code == 201
    assert default_sent.json()["mail_account_id"] == default_acc["id"]
    assert mail_env.sent[-1][2].host == "smtp.default.example"

    # Unassigned non-default mail_account_id without can_use_any -> 403
    refused = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "user_id": str(OTHER_USER_ID),
            "mail_account_id": other_acc["id"],
            "to": ["buyer@example.com"],
            "subject": "Restricted",
            "text": "Hi",
        },
    )
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "MAIL_ACCOUNT_NOT_ASSIGNED"

    # Verify log row for the default account call
    logs = (await db_session.execute(select(MailMessage))).scalars().all()
    assert len(logs) == 1
    assert logs[0].source == "revenue.contract"
    assert logs[0].mail_account_id == uuid.UUID(default_acc["id"])


async def test_19_additional_edge_cases_and_identity_client_chunking(
    async_client, db_session, mail_env, monkeypatch
):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE, permissions.MAIL_SEND)

    # Assignable users endpoint returns active org directory.
    users_res = await async_client.get(f"{BASE}/mail-accounts/assignable-users")
    assert users_res.status_code == 200
    assert users_res.json()["has_more"] is False
    assert len(users_res.json()["data"]) == 3

    # has_more=True triggers per-user lookup for missing user_ids.
    extra_id = uuid.uuid4()
    mail_env.directory.has_more = True
    mail_env.directory.extra_people = [Person(id=extra_id, name="Diana Extra")]
    acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(user_ids=[str(extra_id)]),
        )
    ).json()
    assert [u["name"] for u in acc["users"]] == ["Diana Extra"]

    # DNS rebinding check at send time -> 422 MAIL_HOST_NOT_ALLOWED.
    mail_env.resolves_public = False
    rebind = await async_client.post(
        f"{BASE}/mails",
        json={"mail_account_id": acc["id"], "to": ["a@example.com"], "subject": "Hi", "text": "Body"},
    )
    assert rebind.status_code == 422
    assert rebind.json()["detail"]["code"] == "MAIL_HOST_NOT_ALLOWED"
    mail_env.resolves_public = True

    # Missing encryption key at send time -> 503 ENCRYPTION_UNAVAILABLE and no MailMessage written.
    with monkeypatch.context() as mp:
        mp.setattr(settings, "field_encryption_key", "")
        no_key = await async_client.post(
            f"{BASE}/mails",
            json={"mail_account_id": acc["id"], "to": ["a@example.com"], "subject": "Hi", "text": "Body"},
        )
        assert no_key.status_code == 503
        assert no_key.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"
    assert (await db_session.execute(select(MailMessage))).scalars().all() == []

    # Invalid base64 attachment -> 422.
    bad_b64 = await async_client.post(
        f"{BASE}/mails",
        json={
            "mail_account_id": acc["id"],
            "to": ["a@example.com"],
            "subject": "Bad",
            "text": "Body",
            "attachments": [{"file_name": "a.txt", "mime_type": "text/plain", "content_base64": "not!base64"}],
        },
    )
    assert bad_b64.status_code == 422

    # Internal email with organization_id and SMTP failure commits failed MailMessage before 502.
    mail_env.deliver_error = smtplib.SMTPException("relay denied")
    internal_fail = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "user_id": str(TEST_USER_ID),
            "mail_account_id": acc["id"],
            "can_use_any": True,
            "source": "revenue.proposal",
            "to": ["buyer@example.com"],
            "subject": "Proposal",
            "text": "See attached",
        },
    )
    assert internal_fail.status_code == 502
    failed_row = (await db_session.execute(select(MailMessage))).scalar_one()
    assert failed_row.status == "failed" and failed_row.source == "revenue.proposal"

    # IdentityClient.people_names chunks > 200 ids into batches of 200 and raises 503 on error.
    chunk_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == PEOPLE_NAMES_PATH:
            uids = request.url.params.get_list("user_id")
            chunk_calls.append(len(uids))
            return httpx.Response(200, json={"data": [{"id": uid, "name": f"U-{i}"} for i, uid in enumerate(uids)]})
        if request.url.path == PEOPLE_PATH:
            return httpx.Response(503, json={"code": "DOWN"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://identity") as http:
        client = IdentityClient(http, "tok")
        many_ids = [uuid.uuid4() for _ in range(250)]
        names = await client.people_names(TEST_ORG_ID, [*many_ids, many_ids[0]])
        assert chunk_calls == [200, 50]
        assert len(names) == 250
        with pytest.raises(PeopleDirectoryUnavailableError):
            await client.people(TEST_ORG_ID)


async def test_20_internal_email_log_body_false_omits_sensitive_body(async_client, db_session, mail_env):
    _act_as(permissions.MAIL_ACCOUNT_MANAGE)
    acc = (
        await async_client.post(
            f"{BASE}/mail-accounts",
            json=_account_payload(name="Identity Mail", is_default=True, host="smtp.default.example"),
        )
    ).json()

    sent_secret = "inv_secret_token_alpha"
    res_ok = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "source": "identity.invitation",
            "to": ["invitee@example.com"],
            "subject": "Welcome to Acme",
            "text": f"Activate using {sent_secret}",
            "html": f"<p>Activate using {sent_secret}</p>",
            "can_use_any": False,
            "log_body": False,
        },
    )
    assert res_ok.status_code == 201, res_ok.text
    # Actual outbound message is unchanged and still carries the link.
    msg_sent = mail_env.sent[-1][0]
    assert sent_secret in msg_sent.as_string()

    fail_secret = "prt_secret_token_beta"
    mail_env.deliver_error = smtplib.SMTPException("relay denied")
    res_fail = await async_client.post(
        "/internal/emails",
        json={
            "organization_id": str(TEST_ORG_ID),
            "source": "identity.password_reset",
            "to": ["user@example.com"],
            "subject": "Reset your FBOS password",
            "text": f"Reset using {fail_secret}",
            "html": f"<p>Reset using {fail_secret}</p>",
            "can_use_any": False,
            "log_body": False,
        },
    )
    assert res_fail.status_code == 502

    rows = (await db_session.execute(select(MailMessage))).scalars().all()
    by_status = {row.status: row for row in rows}
    assert set(by_status) == {"sent", "failed"}

    placeholder = "[Not stored: this email contains a private sign-in link.]"
    for row in rows:
        assert row.body_text == placeholder
        assert row.body_html is None
        assert sent_secret not in row.body_text and fail_secret not in row.body_text
    assert by_status["sent"].to_addresses == ["invitee@example.com"]
    assert by_status["failed"].to_addresses == ["user@example.com"]
    assert by_status["failed"].error_message is not None
