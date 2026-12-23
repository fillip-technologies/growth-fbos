"""Emailing invoices and statements to customers (Money plan phase 7, step 7.7)."""
import base64
import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from exceptions import FinanceServiceError, MailUnavailableError
from models.document_email import DocumentEmail
from models.portal import CustomerPortalLink
from services import customer_emails, mail_client
from services.mail_client import MailClient
from tests.conftest import BASE, OTHER_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue
from tests.test_payment_links import _enable_rzp, enc_key, fake_rzp  # noqa: F401 (fixtures)

pytestmark = pytest.mark.asyncio

OTHER = {"X-Organization-Id": str(OTHER_ORG_ID)}
SENDER = {
    "address": "billing@fillip.test", "name": "Fillip Billing", "enabled": True, "accounts": [], "default_account_id": None,
}


class FakeMail:
    """Stands in for communication's /internal/emails; `fail` makes the next sends fail."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail: Exception | None = None

    async def sender(self, organization_id, user_id, can_use_any):
        return dict(SENDER)

    async def send(self, email: dict) -> dict:
        if self.fail is not None:
            raise self.fail
        self.sent.append(email)
        return {"message_id": f"<m{len(self.sent)}@fillip.test>", "from_address": SENDER["address"],
                "from_name": SENDER["name"], "recipients": len(email["to"])}


@pytest.fixture
def mail():
    fake = FakeMail()
    mail_client.start(fake)  # type: ignore[arg-type]
    yield fake
    mail_client.stop()


def _contacts(crm: FakeCrm, cust_id: str) -> None:
    crm.contact_rows[cust_id] = [
        {"name": "Priya", "email": "priya@buyer.test", "designation": "Accounts", "is_primary": True},
        {"name": "Ravi", "email": "ravi@buyer.test", "designation": None, "is_primary": False},
    ]


def _key(value: str | None = None) -> dict:
    return {"Idempotency-Key": value or str(uuid.uuid4())}


def _body(**over) -> dict:
    return {"to": ["priya@buyer.test"], "subject": "Invoice", "message": "Dear Priya,\n\nPlease pay.", **over}


async def test_invoice_draft_and_send_with_portal_and_pay_links(async_client, db_session, crm: FakeCrm, enc_key, fake_rzp, mail):
    calls, _, _ = fake_rzp
    cust_id = customer(crm, name="Buyer Co")
    _contacts(crm, cust_id)
    invoice = await issue(async_client, await draft(async_client, cust_id))
    await _enable_rzp(async_client)

    res = await async_client.get(f"{BASE}/invoices/{invoice['id']}/email-draft")
    assert res.status_code == 200, res.text
    got = res.json()
    assert got["sender"]["address"] == "billing@fillip.test"
    assert [c["email"] for c in got["contacts"]] == ["priya@buyer.test", "ravi@buyer.test"]
    assert got["contacts_available"] is True and got["to"] == ["priya@buyer.test"]
    assert got["subject"] == f"Invoice {invoice['invoice_no']} from Fillip Test Pvt Ltd"
    assert got["message"].startswith("Dear Priya,") and "Amount to pay: INR 1,180.00" in got["message"]
    assert got["emailable"] is True and got["can_pay_online"] is True
    assert got["portal_url"] is None and got["pay_link_url"] is None  # a draft makes nothing
    assert calls == []

    sent = await async_client.post(f"{BASE}/invoices/{invoice['id']}/emails", json=_body(cc=["ravi@buyer.test"]), headers=_key())
    assert sent.status_code == 201, sent.text
    record = sent.json()
    assert record["kind"] == "invoice" and record["to"] == ["priya@buyer.test"] and record["cc"] == ["ravi@buyer.test"]
    assert record["pay_link_url"] == "https://rzp.io/i/link1" and record["portal_url_included"] is True
    assert record["message_id"] == "<m1@fillip.test>" and record["from_address"] == "billing@fillip.test"

    email = mail.sent[0]
    assert "Pay this invoice online: https://rzp.io/i/link1" in email["text"]
    portal = (await db_session.execute(select(CustomerPortalLink))).scalars().one()
    portal_url = (await async_client.get(f"{BASE}/customers/{cust_id}/portal-links")).json()["items"][0]["url"]
    assert f"View your invoices and statement online: {portal_url}" in email["text"]
    assert f'<a href="{portal_url}">' in email["html"] and "Please pay." in email["html"]
    assert email["source"] == "finance.invoice" and email["organization_id"] == str(portal.organization_id)
    assert len(email["attachments"]) == 1
    attachment = email["attachments"][0]
    assert attachment["mime_type"] == "application/pdf" and attachment["file_name"].endswith(".pdf")
    assert base64.b64decode(attachment["content_base64"]).startswith(b"%PDF")

    # Sent again: the same portal and pay links, no new Razorpay link.
    again = await async_client.post(f"{BASE}/invoices/{invoice['id']}/emails", json=_body(), headers=_key())
    assert again.status_code == 201
    assert len(calls) == 1 and portal_url in mail.sent[1]["text"]
    assert len((await db_session.execute(select(CustomerPortalLink))).scalars().all()) == 1

    history = (await async_client.get(f"{BASE}/invoices/{invoice['id']}/emails")).json()["items"]
    assert len(history) == 2 and {h["id"] for h in history} == {record["id"], again.json()["id"]}


async def test_links_can_be_left_out_and_staff_pasted_links_are_not_repeated(async_client, crm: FakeCrm, enc_key, fake_rzp, mail):
    calls, _, _ = fake_rzp
    cust_id = customer(crm, name="Plain Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    await _enable_rzp(async_client)

    res = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/emails",
        json=_body(include_portal_link=False, include_pay_link=False), headers=_key(),
    )
    assert res.status_code == 201, res.text
    assert res.json()["pay_link_url"] is None and res.json()["portal_url_included"] is False
    assert mail.sent[0]["text"] == "Dear Priya,\n\nPlease pay." and calls == []

    made = (await async_client.post(f"{BASE}/invoices/{invoice['id']}/payment-link")).json()["short_url"]
    pasted = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/emails",
        json=_body(message=f"Pay here: {made}", include_portal_link=False), headers=_key(),
    )
    assert pasted.status_code == 201
    assert mail.sent[1]["text"] == f"Pay here: {made}" and pasted.json()["pay_link_url"] == made


async def test_send_refusals_and_failures_leave_no_history(async_client, db_session, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Refused Co")
    unissued = await draft(async_client, cust_id)
    assert (await async_client.get(f"{BASE}/invoices/{unissued['id']}/email-draft")).json()["emailable"] is False
    refused = await async_client.post(f"{BASE}/invoices/{unissued['id']}/emails", json=_body(), headers=_key())
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "NOT_EMAILABLE"

    invoice = await issue(async_client, await draft(async_client, cust_id))
    bad = await async_client.post(f"{BASE}/invoices/{invoice['id']}/emails", json=_body(to=["not-an-address"]), headers=_key())
    assert bad.status_code == 422

    # The mail service fails: 503, nothing in the history (the portal link made for it stays, for next time).
    mail.fail = MailUnavailableError()
    failed = await async_client.post(f"{BASE}/invoices/{invoice['id']}/emails", json=_body(), headers=_key())
    assert failed.status_code == 503 and failed.json()["detail"]["code"] == "MAIL_SERVICE_UNAVAILABLE"
    assert [r.status for r in (await db_session.execute(select(DocumentEmail))).scalars()] == ["failed"]
    assert len((await db_session.execute(select(CustomerPortalLink))).scalars().all()) == 1

    # Email not set up at all: refused before anything is made.
    mail_client.stop()
    unset = await async_client.post(f"{BASE}/invoices/{invoice['id']}/emails", json=_body(), headers=_key())
    assert unset.status_code == 503
    draft_without_mail = (await async_client.get(f"{BASE}/invoices/{invoice['id']}/email-draft")).json()
    assert draft_without_mail["sender"]["enabled"] is False

    # Contacts can't be read: the form still opens, with nobody ticked.
    crm.down = True
    no_contacts = (await async_client.get(f"{BASE}/invoices/{invoice['id']}/email-draft")).json()
    assert no_contacts["contacts_available"] is False and no_contacts["to"] == []


async def test_other_company_cannot_draft_send_or_list(async_client, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Mine Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    for method, path, body in (
        ("get", f"/invoices/{invoice['id']}/email-draft", None),
        ("post", f"/invoices/{invoice['id']}/emails", _body()),
        ("get", f"/invoices/{invoice['id']}/emails", None),
        ("get", f"/customers/{cust_id}/emails", None),
        ("post", f"/customers/{cust_id}/statement/emails", _body()),
    ):
        res = await async_client.request(method.upper(), f"{BASE}{path}", json=body, headers={**OTHER, **_key()})
        assert res.status_code == 404, (path, res.text)
    assert mail.sent == []


async def test_statement_draft_and_send(async_client, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Statement Co")
    _contacts(crm, cust_id)
    await issue(async_client, await draft(async_client, cust_id))

    got = (await async_client.get(f"{BASE}/customers/{cust_id}/statement/email-draft")).json()
    assert got["subject"] == "Statement of account from Fillip Test Pvt Ltd"
    assert got["to"] == ["priya@buyer.test"] and "Balance as of" in got["message"]
    assert got["attachment_name"].startswith("statement-Statement-Co-")

    res = await async_client.post(
        f"{BASE}/customers/{cust_id}/statement/emails", json=_body(subject="Your statement", currency="INR"), headers=_key()
    )
    assert res.status_code == 201, res.text
    record = res.json()
    assert record["kind"] == "statement" and record["invoice_id"] is None and record["currency"] == "INR"
    assert record["period_from"] and record["period_to"] and record["portal_url_included"] is True
    email = mail.sent[0]
    assert email["source"] == "finance.statement"
    assert base64.b64decode(email["attachments"][0]["content_base64"]).startswith(b"%PDF")

    history = (await async_client.get(f"{BASE}/customers/{cust_id}/emails")).json()["items"]
    assert [h["id"] for h in history] == [record["id"]]


async def test_mail_client_relays_communications_reasons():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/email-sender":
            return httpx.Response(500)
        body = json.loads(request.content)
        if body["subject"] == "refused":
            return httpx.Response(422, json={"detail": {"code": "MAIL_NOT_CONFIGURED", "message": "Set up email first"}})
        if body["subject"] == "down":
            return httpx.Response(502)
        return httpx.Response(201, json={"message_id": "x", "from_address": "a@b.c", "from_name": "A", "recipients": 1})

    http = httpx.AsyncClient(base_url="http://comm", transport=httpx.MockTransport(handler))
    client = MailClient(http, "tok")
    assert (await client.sender(uuid.uuid4(), uuid.uuid4(), False))["enabled"] is False
    assert (await client.send({"subject": "ok"}))["message_id"] == "x"
    with pytest.raises(FinanceServiceError) as refused:
        await client.send({"subject": "refused"})
    assert refused.value.status_code == 422 and refused.value.detail["code"] == "MAIL_NOT_CONFIGURED"
    with pytest.raises(MailUnavailableError):
        await client.send({"subject": "down"})
    await http.aclose()


async def test_one_key_sends_one_email_and_two_keys_send_two(async_client, db_session, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Twice Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    for path in (f"/invoices/{invoice['id']}/emails", f"/customers/{cust_id}/statement/emails"):
        before = len(mail.sent)
        key = _key()
        first = await async_client.post(f"{BASE}{path}", json=_body(), headers=key)
        assert first.status_code == 201, first.text
        again = await async_client.post(f"{BASE}{path}", json=_body(), headers=key)
        assert again.status_code == 200 and again.json() == first.json()
        assert len(mail.sent) == before + 1
        other = await async_client.post(f"{BASE}{path}", json=_body(), headers=_key())
        assert other.status_code == 201 and len(mail.sent) == before + 2

        missing = await async_client.post(f"{BASE}{path}", json=_body())
        assert missing.status_code == 400 and missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_a_failed_send_is_retried_with_the_same_key(async_client, db_session, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Retry Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    url = f"{BASE}/invoices/{invoice['id']}/emails"
    key = _key("retry-key")

    mail.fail = MailUnavailableError()
    assert (await async_client.post(url, json=_body(), headers=key)).status_code == 503
    row = (await db_session.execute(select(DocumentEmail))).scalars().one()
    assert row.status == "failed"
    assert (await async_client.get(url)).json()["items"] == []
    assert (await async_client.get(f"{BASE}/customers/{cust_id}/emails")).json()["items"] == []

    # The address was wrong: corrected and sent again from the same form.
    mail.fail = None
    sent = await async_client.post(url, json=_body(to=["ravi@buyer.test"]), headers=key)
    assert sent.status_code == 201, sent.text
    assert sent.json()["to"] == ["ravi@buyer.test"] and len(mail.sent) == 1
    rows = (await db_session.execute(select(DocumentEmail).execution_options(populate_existing=True))).scalars().all()
    assert [(r.status, r.id) for r in rows] == [("sent", uuid.UUID(sent.json()["id"]))]


async def test_a_key_in_flight_or_used_elsewhere_is_refused(async_client, db_session, crm: FakeCrm, enc_key, mail):
    cust_id = customer(crm, name="Busy Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    url = f"{BASE}/invoices/{invoice['id']}/emails"
    key = _key("busy-key")
    assert (await async_client.post(url, json=_body(), headers=key)).status_code == 201

    elsewhere = await async_client.post(f"{BASE}/customers/{cust_id}/statement/emails", json=_body(), headers=key)
    assert elsewhere.status_code == 409 and elsewhere.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    row = (await db_session.execute(select(DocumentEmail))).scalars().one()
    row.status = "sending"
    await db_session.commit()
    busy = await async_client.post(url, json=_body(), headers=key)
    assert busy.status_code == 409 and busy.json()["detail"]["code"] == "EMAIL_ALREADY_SENDING"
    assert len(mail.sent) == 1


async def test_second_click_losing_the_insert_race_sends_nothing(async_client, crm: FakeCrm, enc_key, mail, monkeypatch):
    cust_id = customer(crm, name="Race Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    url = f"{BASE}/invoices/{invoice['id']}/emails"
    key = _key("race-key")
    assert (await async_client.post(url, json=_body(), headers=key)).status_code == 201

    async def saw_nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(customer_emails, "_previous", saw_nothing)
    lost = await async_client.post(url, json=_body(), headers=key)
    assert lost.status_code == 409 and lost.json()["detail"]["code"] == "EMAIL_ALREADY_SENDING"
    assert len(mail.sent) == 1


@pytest.mark.parametrize("key", ["reminder:abc:3", "Reminder:abc:3"])
async def test_staff_cannot_take_a_reminders_key(async_client, db_session, crm: FakeCrm, enc_key, mail, key):
    cust_id = customer(crm, name="Reserved Co")
    invoice = await issue(async_client, await draft(async_client, cust_id))
    for path in (f"/invoices/{invoice['id']}/emails", f"/customers/{cust_id}/statement/emails"):
        res = await async_client.post(f"{BASE}{path}", json=_body(), headers=_key(key))
        assert res.status_code == 422, res.text
    assert mail.sent == [] and (await db_session.execute(select(DocumentEmail))).scalars().all() == []


@pytest.mark.parametrize("changed", [
    {"period_from": "2026-01-01"}, {"period_to": "2026-02-27"}, {"currency": "USD"},
])
async def test_a_statement_key_is_tied_to_its_period(async_client, crm: FakeCrm, enc_key, mail, changed):
    cust_id = customer(crm, name="Period Co")
    url = f"{BASE}/customers/{cust_id}/statement/emails"
    body = {"period_from": "2026-02-01", "period_to": "2026-02-28", "currency": "INR"}
    headers = _key()
    assert (await async_client.post(url, json=_body(**body), headers=headers)).status_code == 201
    assert (await async_client.post(url, json=_body(**body), headers=headers)).status_code == 200
    other = await async_client.post(url, json=_body(**(body | changed)), headers=headers)
    assert other.status_code == 409 and other.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(mail.sent) == 1
