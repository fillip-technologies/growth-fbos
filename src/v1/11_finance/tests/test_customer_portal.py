"""Customer portal links and the public portal pages (Money plan phase 7, step 7.6)."""
from contextlib import asynccontextmanager
import uuid

import httpx
import pytest
from sqlalchemy import select

from config import settings
from main import app
from models.portal import CustomerPortalLink
from services import crypto, customer_portal
from tests.conftest import BASE, OTHER_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, pay
from tests.test_payment_links import _enable_rzp, enc_key, fake_rzp  # noqa: F401 (fixtures)

pytestmark = pytest.mark.asyncio

OTHER = {"X-Organization-Id": str(OTHER_ORG_ID)}


@asynccontextmanager
async def anonymous():
    """A caller with no login at all (the customer's browser)."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _token(url: str) -> str:
    return url.rsplit("/", 1)[-1]


async def _make_link(async_client, customer_id: str) -> dict:
    res = await async_client.post(f"{BASE}/customers/{customer_id}/portal-links")
    assert res.status_code == 201, res.text
    return res.json()


async def test_staff_make_list_rotate_and_revoke_links(async_client, db_session, crm: FakeCrm, enc_key):
    cust_id = customer(crm, name="Portal Co")
    await draft(async_client, cust_id)  # Money keeps its copy of the customer from here on.

    first = await _make_link(async_client, cust_id)
    assert first["status"] == "active"
    assert first["url"].startswith(settings.portal_base_url.rstrip("/") + "/")
    token = _token(first["url"])
    assert len(token) >= 40 and first["token_preview"] == token[:6]

    # Stored hashed (and encrypted), never in the clear.
    row = await db_session.get(CustomerPortalLink, uuid.UUID(first["id"]))
    assert row.token_hash == customer_portal.hash_token(token)
    assert token not in (row.token_hash, row.token_encrypted)
    assert crypto.decrypt(row.token_encrypted) == token

    async with anonymous() as public:
        assert (await public.get(f"{BASE}/public/portal/{token}")).status_code == 200

        # A new link revokes the old one.
        second = await _make_link(async_client, cust_id)
        assert (await public.get(f"{BASE}/public/portal/{token}")).status_code == 404
        listed = (await async_client.get(f"{BASE}/customers/{cust_id}/portal-links")).json()["items"]
        assert [item["id"] for item in listed] == [second["id"], first["id"]]
        assert listed[0]["url"] == second["url"]
        assert listed[1]["status"] == "revoked" and listed[1]["url"] is None
        assert listed[1]["last_opened_at"] is not None and listed[1]["open_count"] == 1

        assert await customer_portal.active_link_url(db_session, row.organization_id, uuid.UUID(cust_id)) == second["url"]

        # Another company cannot see, make or revoke this customer's links.
        assert (await async_client.get(f"{BASE}/customers/{cust_id}/portal-links", headers=OTHER)).status_code == 404
        assert (await async_client.post(f"{BASE}/customers/{cust_id}/portal-links", headers=OTHER)).status_code == 404
        refused = await async_client.delete(f"{BASE}/customers/{cust_id}/portal-links/{second['id']}", headers=OTHER)
        assert refused.status_code == 404

        revoked = await async_client.delete(f"{BASE}/customers/{cust_id}/portal-links/{second['id']}")
        assert revoked.status_code == 204
        assert (await public.get(f"{BASE}/public/portal/{_token(second['url'])}")).status_code == 404
        assert await customer_portal.active_link_url(db_session, row.organization_id, uuid.UUID(cust_id)) is None

        for bad in ("nope", "x" * 200):
            res = await public.get(f"{BASE}/public/portal/{bad}")
            assert res.status_code == 404 and res.json()["detail"]["code"] == "PORTAL_LINK_NOT_FOUND"


async def test_making_a_link_needs_the_encryption_key(async_client, db_session, crm: FakeCrm, monkeypatch):
    cust_id = customer(crm, name="No Key Co")
    await draft(async_client, cust_id)
    monkeypatch.setattr(settings, "field_encryption_key", "")
    res = await async_client.post(f"{BASE}/customers/{cust_id}/portal-links")
    assert res.status_code == 503 and res.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"
    assert (await db_session.execute(select(CustomerPortalLink))).scalars().all() == []


async def test_public_pages_show_only_this_customers_issued_documents(async_client, crm: FakeCrm, enc_key):
    cust_id = customer(crm, name="Mine Co")
    other_id = customer(crm, name="Theirs Co")
    mine = await issue(async_client, await draft(async_client, cust_id))
    paid = await issue(async_client, await draft(async_client, cust_id, price=500.0))
    assert (await pay(async_client, cust_id, 590.0, paid["id"])).status_code == 201
    hidden_draft = await draft(async_client, cust_id)
    theirs = await issue(async_client, await draft(async_client, other_id))
    token = _token((await _make_link(async_client, cust_id))["url"])

    async with anonymous() as public:
        summary = (await public.get(f"{BASE}/public/portal/{token}")).json()
        assert summary["customer_name"] == "Mine Co Pvt Ltd"
        assert summary["company_name"] == "Fillip Test Pvt Ltd"
        assert summary["can_pay_online"] is False
        assert summary["balances"] == [
            {"currency": "INR", "outstanding": "1180.00", "amount_to_pay": "1180.00", "overdue": "0.00", "open_invoices": 1}
        ]

        listed = (await public.get(f"{BASE}/public/portal/{token}/invoices")).json()
        assert listed["total"] == 2
        assert {item["id"] for item in listed["items"]} == {mine["id"], paid["id"]}
        assert "notes" not in listed["items"][0] and "client_id" not in listed["items"][0]
        open_only = (await public.get(f"{BASE}/public/portal/{token}/invoices", params={"open": "true"})).json()
        assert [item["id"] for item in open_only["items"]] == [mine["id"]]

        pdf = await public.get(f"{BASE}/public/portal/{token}/invoices/{mine['id']}/pdf")
        assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
        assert pdf.content.startswith(b"%PDF")

        # Another customer's invoice, a draft, or an unknown id: all "not found".
        for invoice_id in (theirs["id"], hidden_draft["id"], str(uuid.uuid4())):
            res = await public.get(f"{BASE}/public/portal/{token}/invoices/{invoice_id}/pdf")
            assert res.status_code == 404, invoice_id

        statement = await public.get(f"{BASE}/public/portal/{token}/statement.pdf")
        assert statement.status_code == 200 and statement.content.startswith(b"%PDF")


async def test_public_pay_link(async_client, crm: FakeCrm, enc_key, fake_rzp):
    calls, _, _ = fake_rzp
    cust_id = customer(crm, name="Payer Co")
    other_id = customer(crm, name="Other Payer Co")
    mine = await issue(async_client, await draft(async_client, cust_id))
    paid = await issue(async_client, await draft(async_client, cust_id, price=500.0))
    assert (await pay(async_client, cust_id, 590.0, paid["id"])).status_code == 201
    theirs = await issue(async_client, await draft(async_client, other_id))
    token = _token((await _make_link(async_client, cust_id))["url"])

    async with anonymous() as public:
        unavailable = await public.post(f"{BASE}/public/portal/{token}/invoices/{mine['id']}/payment-link")
        assert unavailable.status_code == 409
        assert unavailable.json()["detail"]["code"] == "ONLINE_PAYMENT_UNAVAILABLE"

        await _enable_rzp(async_client)
        listed = (await public.get(f"{BASE}/public/portal/{token}/invoices")).json()["items"]
        assert {item["id"]: item["can_pay_online"] for item in listed} == {mine["id"]: True, paid["id"]: False}

        res = await public.post(f"{BASE}/public/portal/{token}/invoices/{mine['id']}/payment-link")
        assert res.status_code == 200, res.text
        assert res.json() == {"url": "https://rzp.io/i/link1", "amount": "1180.00", "currency": "INR"}
        again = await public.post(f"{BASE}/public/portal/{token}/invoices/{mine['id']}/payment-link")
        assert again.json()["url"] == "https://rzp.io/i/link1"
        assert len(calls) == 1

        assert (await public.post(f"{BASE}/public/portal/{token}/invoices/{theirs['id']}/payment-link")).status_code == 404
        settled = await public.post(f"{BASE}/public/portal/{token}/invoices/{paid['id']}/payment-link")
        assert settled.status_code == 409 and settled.json()["detail"]["code"] == "PAYMENT_LINK_NOT_ALLOWED"
        assert len(calls) == 1


async def test_two_links_made_at_once_leave_one_active(async_client, db_session, crm: FakeCrm, enc_key, monkeypatch):
    """P7R.14: if a second click slips past the lock, the unique key refuses it and the first link stays."""
    cust_id = customer(crm, name="Race Co")
    await draft(async_client, cust_id)
    first = await _make_link(async_client, cust_id)

    async def none_active(*_args):
        return []  # the second request read before the first one committed

    monkeypatch.setattr(customer_portal, "_active_rows", none_active)
    res = await async_client.post(f"{BASE}/customers/{cust_id}/portal-links")
    assert res.status_code == 409 and res.json()["detail"]["code"] == "PORTAL_LINK_CONFLICT"
    monkeypatch.undo()

    await db_session.rollback()
    rows = (await db_session.execute(select(CustomerPortalLink))).scalars().all()
    assert [(str(r.id), r.revoked_at) for r in rows] == [(first["id"], None)]
    async with anonymous() as public:
        assert (await public.get(f"{BASE}/public/portal/{_token(first['url'])}")).status_code == 200
