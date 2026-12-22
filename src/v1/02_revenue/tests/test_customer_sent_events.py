"""A proposal, quotation or contract emailed from the Send email window also raises `revenue.<x>.sent.v1`."""

import uuid

import pytest
from sqlalchemy import select

from exceptions import MailUnavailableError
from models.client import ClientContact
from services.mail_client import mail_client
from services.notification_client import notification_client
from tests.test_contract_emails import _contract_with_contact
from tests.test_notifications import sent  # noqa: F401  (fixture)
from tests.test_proposals import _email as proposal_email, _if_match, _opportunity_with_contact, _with_services
from tests.test_quotation_emails import _email, _quote_with_contact, outbox, quotation_files  # noqa: F401  (fixtures)
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


def _raised(sent: list[dict]) -> list[dict]:
    """The `.sent.v1` events (setting things up raises others)."""
    return [e for e in sent if e["event_type"].endswith(".sent.v1")]


async def _give_the_contact_a_phone(db_session, phone: str) -> None:
    contact = (await db_session.execute(select(ClientContact).where(ClientContact.email == "asha@client.test"))).scalars().first()
    contact.phone = phone
    await db_session.commit()


async def test_an_emailed_contract_raises_its_event_for_the_contact_it_went_to(async_client, db_session, outbox, sent):
    contract = await _contract_with_contact(async_client, db_session)
    await _give_the_contact_a_phone(db_session, "+91 98765 43210")

    res = await async_client.post(f"{BASE}/contracts/{contract['id']}/emails", json=_email(subject="Our contract"))
    assert res.status_code == 201, res.text
    await notification_client.drain()

    assert len(outbox) == 1  # the email itself still goes out from here, once
    [event] = _raised(sent)
    assert event["event_type"] == "revenue.contract.sent.v1"
    assert event["customer"] == {"email": "asha@client.test", "name": "Asha Rao", "phone": "+91 98765 43210"}
    assert event["data"]["document_number"] == contract["contract_no"]
    assert event["data"]["customer_name"] == "Asha Rao"
    assert event["data"]["document_link"] == ""
    assert event["subject"] == {"type": "contract", "id": contract["id"]}
    assert event["action_url"] == f"/contracts/{contract['id']}"
    assert event["recipients_by_role"] == {}  # the owner here is the person who sent it, who is never told about their own action


async def test_an_emailed_quotation_raises_its_event(async_client, db_session, outbox, quotation_files, sent):
    _, quote = await _quote_with_contact(async_client, db_session)

    res = await async_client.post(
        f"{BASE}/quotations/{quote['id']}/emails", json=_email(), headers={"If-Match": f'"{quote["version"]}"'}
    )
    assert res.status_code == 201, res.text
    await notification_client.drain()

    [event] = _raised(sent)
    assert event["event_type"] == "revenue.quotation.sent.v1"
    assert event["customer"]["email"] == "asha@client.test"
    assert event["data"]["document_number"] == quote["quote_no"]
    assert event["action_url"] == f"/quotations/{quote['id']}"


async def test_an_emailed_proposal_raises_its_event(async_client, db_session, outbox, sent):
    qualified = await _opportunity_with_contact(async_client, db_session, requirements="Needs billing")
    proposal = await _with_services(async_client, qualified["opportunity"]["id"])

    res = await async_client.post(f"{BASE}/proposals/{proposal['id']}/emails", json=proposal_email(), headers=_if_match(proposal))
    assert res.status_code == 201, res.text
    await notification_client.drain()

    [event] = _raised(sent)
    assert event["event_type"] == "revenue.proposal.sent.v1"
    assert event["customer"]["name"] == "Asha Rao"
    assert event["data"]["document_number"] == proposal["proposal_no"]
    assert event["action_url"] == f"/opportunities/{qualified['opportunity']['id']}"


async def test_a_phone_communication_would_refuse_is_left_out(async_client, db_session, outbox, sent):
    contract = await _contract_with_contact(async_client, db_session)
    await _give_the_contact_a_phone(db_session, "call after lunch")

    await async_client.post(f"{BASE}/contracts/{contract['id']}/emails", json=_email())
    await notification_client.drain()

    [event] = _raised(sent)
    assert "phone" not in event["customer"] and event["customer"]["email"] == "asha@client.test"


async def test_an_address_that_is_not_a_contact_still_gets_an_event(async_client, db_session, outbox, sent):
    contract = await _contract_with_contact(async_client, db_session)

    await async_client.post(f"{BASE}/contracts/{contract['id']}/emails", json=_email(to=["someone@else.test"]))
    await notification_client.drain()

    [event] = _raised(sent)
    assert event["customer"] == {"email": "someone@else.test"}
    assert event["data"]["customer_name"]  # the customer company's name


async def test_no_event_when_the_email_did_not_leave(async_client, db_session, outbox, sent, monkeypatch):
    contract = await _contract_with_contact(async_client, db_session)

    async def unavailable(email: dict) -> dict:
        raise MailUnavailableError()

    monkeypatch.setattr(mail_client, "send", unavailable)
    res = await async_client.post(f"{BASE}/contracts/{contract['id']}/emails", json=_email())
    await notification_client.drain()

    assert res.status_code == 503
    assert _raised(sent) == []
