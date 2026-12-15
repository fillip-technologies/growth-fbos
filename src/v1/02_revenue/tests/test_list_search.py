"""`q` on the opportunity, contract, invoice and payment lists, and their new filters."""
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client
from models.opportunity import Opportunity
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_journeys import EVERYTHING, _sale
from tests.test_permissions import client_as  # noqa: F401  (fixture)

BASE = "/api/revenue/v1"
pytestmark = pytest.mark.asyncio


async def found(client, path: str, **params) -> list[str]:
    response = await client.get(f"{BASE}/{path}", params=params)
    assert response.status_code == 200, response.text
    return [row.get("invoice_no") or row.get("contract_no") or row.get("name") or row.get("code") for row in response.json()["data"]]


async def other_customer(db: AsyncSession) -> None:
    """Globex, with an opportunity of its own, to be left out."""
    globex = Client(organization_id=TEST_ORG_ID, code="C-GLX", name="Globex", legal_name="Globex Industries Ltd",
                    client_type="company", owner_user_id=TEST_USER_ID)
    db.add(globex)
    await db.flush()
    db.add(Opportunity(organization_id=TEST_ORG_ID, client_id=globex.id, name="ERP rollout", status="qualification",
                       expected_value=5, owner_user_id=TEST_USER_ID, expected_close_date=date(2027, 3, 1)))
    await db.commit()


async def test_each_list_finds_by_number_customer_or_opportunity(db_session: AsyncSession, client_as):
    await _sale(db_session)
    await other_customer(db_session)
    me = client_as(*EVERYTHING)

    assert await found(me, "opportunities", q="website") == ["Website"]
    assert await found(me, "opportunities", q="globex industries") == ["ERP rollout"]
    assert await found(me, "contracts", q="ct-1") == ["CT-1"]
    assert await found(me, "contracts", q="Website") == ["CT-1"]  # the opportunity it came from
    assert await found(me, "contracts", q="globex") == []
    assert await found(me, "invoices", q="inv-2") == ["INV-2"]
    assert sorted(await found(me, "invoices", q="acme"), key=str) == sorted(["INV-1", "INV-2", None], key=str)
    assert len(await found(me, "invoices", q="website")) == 3
    assert await found(me, "payments", q="rc-1") == ["RC-1"]
    assert await found(me, "payments", q="ACME") == ["RC-1"]
    assert await found(me, "payments", q="globex") == []


async def test_short_queries_narrow_nothing_and_wildcards_are_literal(db_session: AsyncSession, client_as):
    await _sale(db_session)
    me = client_as(*EVERYTHING)
    assert len(await found(me, "invoices", q="a")) == 3
    assert await found(me, "invoices", q="%%") == []


async def test_opportunities_by_expected_close_and_invoices_by_type(db_session: AsyncSession, client_as):
    await other_customer(db_session)
    me = client_as(*EVERYTHING)
    assert await found(me, "opportunities", expected_close_from="2027-03-01", expected_close_to="2027-03-01") == ["ERP rollout"]
    assert await found(me, "opportunities", expected_close_from="2027-03-02") == []
    assert await found(me, "opportunities", expected_close_to="2027-02-28") == []

    await _sale(db_session)
    assert len(await found(me, "invoices", doc_type="tax_invoice")) == 3
    assert await found(me, "invoices", doc_type="proforma") == []
    assert (await me.get(f"{BASE}/invoices", params={"doc_type": "receipt"})).status_code == 422


async def test_customers_list_finds_by_code_name_gstin_or_contact(db_session: AsyncSession, client_as):
    from models.client import ClientContact

    acme = Client(organization_id=TEST_ORG_ID, code="C-ACM", name="Acme", legal_name="Acme Traders Pvt Ltd",
                  gstin="10ABCDE1234F1Z5", client_type="company", owner_user_id=TEST_USER_ID)
    db_session.add(acme)
    await db_session.flush()
    db_session.add(ClientContact(client_id=acme.id, name="Ravi Kumar", email="ravi@acme.in", phone="9876500000"))
    await db_session.commit()
    await other_customer(db_session)
    me = client_as("revenue.client.read")

    assert await found(me, "clients", q="acme") == ["Acme"]
    assert await found(me, "clients", q="c-glx") == ["Globex"]
    assert await found(me, "clients", q="globex industries") == ["Globex"]
    assert await found(me, "clients", q="abcde1234") == ["Acme"]
    assert await found(me, "clients", q="ravi@") == ["Acme"]
    assert await found(me, "clients", q="98765") == ["Acme"]
    assert len(await found(me, "clients", q="a")) == 2  # under 2 characters narrows nothing
    assert await found(me, "clients", q="%%") == []
    assert await found(me, "clients", q="acme", page=1, limit=10) == ["Acme"]
