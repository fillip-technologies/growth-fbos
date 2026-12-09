"""GET /leads lists the newest leads first and pages through all of them."""

from datetime import datetime

import pytest

from models.lead import Lead
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


async def test_newest_first_across_pages(async_client, db_session):
    added = {
        "LD-1": datetime(2026, 11, 1, 9, 0),
        "LD-2": datetime(2026, 11, 3, 9, 0),
        "LD-3": datetime(2026, 11, 3, 9, 0),  # same second as LD-2: both must still show
        "LD-4": datetime(2026, 11, 5, 9, 0),
        "LD-5": datetime(2026, 11, 2, 9, 0),
    }
    for name, created_at in added.items():
        db_session.add(
            Lead(organization_id=TEST_ORG_ID, name=name, contact_name=name, owner_user_id=TEST_USER_ID,
                 status="new", created_at=created_at)
        )
    await db_session.commit()

    seen, cursor = [], None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        body = (await async_client.get(f"{BASE}/leads", params=params)).json()
        seen += [(lead["code"], lead["created_at"][:10]) for lead in body["data"]]
        if not body["page"]["has_more"]:
            break
        cursor = body["page"]["next_cursor"]

    assert [code for code, _ in seen][0] == "LD-4"
    assert sorted(code for code, _ in seen) == sorted(added)
    assert [day for _, day in seen] == sorted((day for _, day in seen), reverse=True)


async def test_q_finds_by_code_contact_or_company(async_client, db_session):
    rows = [
        ("LD-10", "Asha Rao", "asha@acme.in", "+91 98100 11111", "Acme Pvt Ltd"),
        ("LD-11", "Ravi Kumar", "ravi@globex.com", "+91 98200 22222", "Globex"),
        ("LD-12", "Meena 100%", None, None, None),
    ]
    for name, contact, email, phone, company in rows:
        db_session.add(
            Lead(organization_id=TEST_ORG_ID, name=name, contact_name=contact, contact_email=email,
                 contact_phone=phone, company_name=company, owner_user_id=TEST_USER_ID, status="new")
        )
    await db_session.commit()

    async def codes(**params):
        body = (await async_client.get(f"{BASE}/leads", params=params)).json()
        return sorted(lead["code"] for lead in body["data"])

    assert await codes(q="ld-11") == ["LD-11"]
    assert await codes(q="ASHA") == ["LD-10"]
    assert await codes(q="globex.com") == ["LD-11"]
    assert await codes(q="98200") == ["LD-11"]
    assert await codes(q="acme pvt") == ["LD-10"]
    assert await codes(q="0%") == ["LD-12"]  # % is matched as itself
    assert await codes(q="x") == ["LD-10", "LD-11", "LD-12"]  # under 2 characters narrows nothing
    assert await codes(q="nobody") == []
    assert await codes(q="ravi", status="contacted") == []
