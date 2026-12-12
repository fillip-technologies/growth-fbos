"""Emailing a quotation and the files chosen from it to the customer."""

import base64
import uuid

import httpx
import pytest
from sqlalchemy import delete, select

from exceptions import MailUnavailableError, RevenueServiceError
from models.activity import Activity
from models.client import ClientContact
from services import customer_email
from services.identity_client import Actor
from services.mail_client import MailClient, mail_client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import ADDRESS, BASE, CONSENT, _act, _qualified_lead, _quotation, _worked_lead

pytestmark = pytest.mark.asyncio


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Communication stood in for: emails are captured, the sender is sales@acme.test."""
    sent: list[dict] = []

    async def send(email: dict) -> dict:
        sent.append(email)
        return {"message_id": "<1@acme.test>", "from_address": "sales@acme.test", "from_name": "Acme", "recipients": 1}

    async def sender(organization_id=None, user_id=None, can_use_any=False) -> dict:
        return {
            "address": "sales@acme.test",
            "name": "Acme",
            "enabled": True,
            "accounts": [],
            "default_account_id": None,
        }

    monkeypatch.setattr(mail_client, "send", send)
    monkeypatch.setattr(mail_client, "sender", sender)
    return sent


@pytest.fixture
def quotation_files(fake_documents, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    """Files attached to quotations, by quotation id; their content is their name."""
    files: dict[str, list[dict]] = {}

    stored_files, stored_download = fake_documents.list_for_subject, fake_documents.download

    async def list_for_subject(authorization, organization_id, subject):
        return files.get(str(subject.id), []) + await stored_files(authorization, organization_id, subject)

    async def download(authorization, organization_id, document_id, version_no, timeout):
        doc = next((d for docs in files.values() for d in docs if d["id"] == str(document_id)), None)
        if doc is None:  # the quotation's own PDF, stored when it was sent
            return await stored_download(authorization, organization_id, document_id, version_no, timeout)
        return doc["current_version"]["file_name"].encode()

    monkeypatch.setattr(fake_documents, "list_for_subject", list_for_subject, raising=False)
    monkeypatch.setattr(fake_documents, "download", download, raising=False)
    return files


def _file(name: str, size: int = 10) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "current_version": {"version_no": 1, "file_name": name, "mime_type": "application/pdf", "size_bytes": size},
    }


async def _quote_with_contact(client: httpx.AsyncClient, db_session) -> tuple[dict, dict]:
    converted = await _qualified_lead(client)
    db_session.add(ClientContact(client_id=uuid.UUID(converted["client"]["id"]), name="Asha Rao", email="asha@client.test", is_primary=True))
    await db_session.commit()
    return converted, await _quotation(client, converted["opportunity"]["id"])


def _email(**overrides) -> dict:
    return {"to": ["asha@client.test"], "subject": "Our quotation", "message": "Please see attached."} | overrides


async def test_draft_offers_contacts_and_sender(async_client, db_session, outbox):
    _, quote = await _quote_with_contact(async_client, db_session)

    res = await async_client.get(f"{BASE}/quotations/{quote['id']}/email-draft")

    assert res.status_code == 200, res.json()
    draft = res.json()
    assert draft["sender"] == {
        "address": "sales@acme.test",
        "name": "Acme",
        "enabled": True,
        "accounts": [],
        "default_account_id": None,
    }
    assert draft["to"] == ["asha@client.test"]
    assert draft["contacts"][0]["name"] == "Asha Rao"
    assert quote["quote_no"] in draft["subject"]
    assert draft["message"].startswith("Dear Asha Rao,")
    assert draft["marks_sent"] is True and draft["emailable"] is True


async def test_emails_chosen_files_marks_sent_and_logs_activity(async_client, db_session, outbox, quotation_files):
    converted, quote = await _quote_with_contact(async_client, db_session)
    chosen, other = _file("quote.pdf"), _file("internal-notes.pdf")
    quotation_files[quote["id"]] = [chosen, other]

    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails",
        json=_email(cc=["boss@client.test", "BOSS@client.test"], bcc=["me@acme.test"], document_ids=[chosen["id"]]),
        headers={"If-Match": f'"{quote["version"]}"'},
    )

    assert res.status_code == 201, res.json()
    body = res.json()
    assert body["from_address"] == "sales@acme.test"
    assert body["cc"] == ["boss@client.test"]
    # The quotation's own PDF goes first, then the files chosen.
    pdf_name = f"{quote['quote_no']} rev 1.pdf"
    assert [f["file_name"] for f in body["attachments"]] == [pdf_name, "quote.pdf"]
    assert body["quotation"]["status"] == "sent"

    email = outbox[0]
    assert email["to"] == ["asha@client.test"] and email["bcc"] == ["me@acme.test"]
    assert [a["file_name"] for a in email["attachments"]] == [pdf_name, "quote.pdf"]
    assert base64.b64decode(email["attachments"][0]["content_base64"]).startswith(b"%PDF")
    assert base64.b64decode(email["attachments"][1]["content_base64"]) == b"quote.pdf"
    assert body["quotation"]["pdf_document_id"] and body["quotation"]["pdf_version_no"] == 1
    assert body["message_id"] == "<1@acme.test>"

    activities = (await db_session.execute(select(Activity).where(Activity.activity_type == "email"))).scalars().all()
    assert len(activities) == 1
    assert str(activities[0].subject_id) == converted["opportunity"]["id"]
    assert "asha@client.test" in activities[0].summary and "quote.pdf" in activities[0].summary


async def test_sent_quotation_can_be_emailed_again(async_client, db_session, outbox, quotation_files):
    _, quote = await _quote_with_contact(async_client, db_session)
    sent = (await _act(async_client, quote, "send")).json()

    res = await async_client.post(f"{BASE}/quotations/{sent['id']}/emails", json=_email())

    assert res.status_code == 201, res.json()
    assert res.json()["quotation"]["version"] == sent["version"]


async def test_file_not_on_the_quotation_is_refused(async_client, db_session, outbox, quotation_files):
    _, quote = await _quote_with_contact(async_client, db_session)

    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails",
        json=_email(document_ids=[str(uuid.uuid4())]),
        headers={"If-Match": f'"{quote["version"]}"'},
    )

    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "DOCUMENT_NOT_ATTACHED"
    assert outbox == []


async def test_too_large_files_are_refused(async_client, db_session, outbox, quotation_files):
    _, quote = await _quote_with_contact(async_client, db_session)
    big = _file("huge.zip", size=50 * 1024 * 1024)
    quotation_files[quote["id"]] = [big]

    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails",
        json=_email(document_ids=[big["id"]]),
        headers={"If-Match": f'"{quote["version"]}"'},
    )

    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "ATTACHMENTS_TOO_LARGE"


async def test_bad_address_is_refused(async_client, db_session, outbox):
    _, quote = await _quote_with_contact(async_client, db_session)
    res = await async_client.post(f"{BASE}/quotations/{quote['id']}/emails", json=_email(to=["asha at client"]))
    assert res.status_code == 422


async def test_quotation_awaiting_approval_is_not_emailed(async_client, db_session, outbox):
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"], discount_pct=30)
    pending = (await _act(async_client, quote, "submit")).json()
    assert pending["status"] == "pending_approval"

    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails", json=_email(), headers={"If-Match": f'"{pending["version"]}"'}
    )

    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "QUOTATION_NOT_EMAILABLE"
    assert outbox == []
    draft = await async_client.get(f"{BASE}/quotations/{quote['id']}/email-draft")
    assert draft.json()["emailable"] is False


async def test_failed_mail_leaves_quotation_unsent(async_client, db_session, quotation_files, monkeypatch):
    _, quote = await _quote_with_contact(async_client, db_session)

    async def unavailable(email: dict) -> dict:
        raise MailUnavailableError()

    monkeypatch.setattr(mail_client, "send", unavailable)
    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails", json=_email(), headers={"If-Match": f'"{quote["version"]}"'}
    )

    assert res.status_code == 503
    await db_session.rollback()
    after = await async_client.get(f"{BASE}/quotations/{quote['id']}")
    assert after.json()["status"] == "draft"


async def _ravi_quote(async_client) -> dict:
    lead_id, etag = await _worked_lead(async_client, contact_name="Ravi Kumar", contact_email="ravi@client.test")
    converted = await async_client.post(
        f"{BASE}/leads/{lead_id}/qualify",
        json={
            "new_client": {
                "name": "Ravi Traders",
                "legal_name": "Ravi Traders Pvt Ltd",
                "billing_address": ADDRESS,
                "owner_user_id": str(TEST_USER_ID),
            },
            "opportunity": {
                "name": "Website",
                "expected_value": {"amount": 1000, "currency": "INR"},
                "expected_close_date": "2026-12-31",
            },
        },
        headers={"If-Match": etag},
    )
    assert converted.status_code == 200, converted.json()
    return await _quotation(async_client, converted.json()["opportunity"]["id"])


async def test_the_qualified_leads_contact_is_the_customers_primary(async_client, outbox):
    quote = await _ravi_quote(async_client)

    draft = (await async_client.get(f"{BASE}/quotations/{quote['id']}/email-draft")).json()

    assert draft["to"] == ["ravi@client.test"]
    assert draft["contacts"] == [{"name": "Ravi Kumar", "email": "ravi@client.test", "designation": None, "is_primary": True}]
    assert draft["message"].startswith("Dear Ravi Kumar,")


async def test_draft_falls_back_to_the_leads_email(async_client, db_session, outbox):
    """A customer whose contacts were removed (or converted before contacts were copied): the lead's email fills To."""
    quote = await _ravi_quote(async_client)
    await db_session.execute(delete(ClientContact).where(ClientContact.client_id == uuid.UUID(quote["client"]["id"])))
    await db_session.commit()

    draft = (await async_client.get(f"{BASE}/quotations/{quote['id']}/email-draft")).json()

    assert draft["to"] == ["ravi@client.test"]
    assert draft["contacts"] == [
        {"name": "Ravi Kumar", "email": "ravi@client.test", "designation": "From the lead", "is_primary": False}
    ]


async def test_quotation_with_changes_requested_can_be_emailed_again(async_client, db_session, outbox, quotation_files):
    _, quote = await _quote_with_contact(async_client, db_session)
    sent = (await _act(async_client, quote, "send")).json()
    changed = await async_client.post(
        f"{BASE}/quotations/{sent['id']}/change-requests", json={"note": "Cheaper please"}, headers={"If-Match": f'"{sent["version"]}"'}
    )

    res = await async_client.post(f"{BASE}/quotations/{sent['id']}/emails", json=_email())

    assert res.status_code == 201, res.json()
    assert res.json()["quotation"]["status"] == "changes_requested"
    assert res.json()["quotation"]["version"] == changed.json()["version"]


async def test_draft_sender_accounts_and_send_carries_mail_controller_fields(
    async_client, db_session, outbox, quotation_files, monkeypatch
):
    _, quote = await _quote_with_contact(async_client, db_session)
    account_id = str(uuid.uuid4())
    sender_calls: list[tuple] = []

    async def sender_with_accounts(organization_id=None, user_id=None, can_use_any=False) -> dict:
        sender_calls.append((organization_id, user_id, can_use_any))
        return {
            "address": "sales@acme.test",
            "name": "Acme",
            "enabled": True,
            "default_account_id": account_id,
            "accounts": [
                {
                    "id": account_id,
                    "name": "Sales Desk",
                    "from_name": "Acme Sales",
                    "from_address": "sales@acme.test",
                    "is_default": True,
                }
            ],
        }

    monkeypatch.setattr(mail_client, "sender", sender_with_accounts)
    draft_res = await async_client.get(f"{BASE}/quotations/{quote['id']}/email-draft")
    assert draft_res.status_code == 200, draft_res.json()
    assert sender_calls == [(TEST_ORG_ID, TEST_USER_ID, True)]
    assert draft_res.json()["sender"]["default_account_id"] == account_id
    assert draft_res.json()["sender"]["accounts"] == [
        {
            "id": account_id,
            "name": "Sales Desk",
            "from_name": "Acme Sales",
            "from_address": "sales@acme.test",
            "is_default": True,
        }
    ]

    send_res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails",
        json=_email(mail_account_id=account_id),
        headers={"If-Match": f'"{quote["version"]}"'},
    )
    assert send_res.status_code == 201, send_res.json()
    sent = outbox[-1]
    assert sent["organization_id"] == str(TEST_ORG_ID)
    assert sent["user_id"] == str(TEST_USER_ID)
    assert sent["mail_account_id"] == account_id
    assert sent["source"] == "revenue.quotation"
    assert sent["can_use_any"] is True


@pytest.mark.parametrize(
    ("status_code", "code"),
    [
        (403, "MAIL_ACCOUNT_NOT_ASSIGNED"),
        (404, "MAIL_ACCOUNT_NOT_FOUND"),
        (422, "MAIL_ACCOUNT_PAUSED"),
    ],
)
async def test_mail_client_relays_communication_account_errors(status_code: int, code: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"detail": {"code": code, "message": "Problem", "status": status_code}},
        )

    client = MailClient()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://comm") as http:
        client.start(http, "secret")
        with pytest.raises(RevenueServiceError) as exc_info:
            await client.send({"to": ["a@b.test"], "subject": "Hi", "text": "Hi"})
    assert exc_info.value.status_code == status_code
    assert exc_info.value.code == code


async def test_can_use_any_mail_account_checks_manage_permission():
    plain_member = Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Member",
        permissions=frozenset({"communication.mail.send"}),
    )
    mail_manager = Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Manager",
        permissions=frozenset({"communication.mail_account.manage"}),
    )
    assert customer_email.can_use_any_mail_account(plain_member) is False
    assert customer_email.can_use_any_mail_account(mail_manager) is True
