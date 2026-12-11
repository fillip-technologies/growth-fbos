"""
Lists that page by cursor also page by number: `page=` skips to that page of the same order and
answers `page.total`; without it nothing changes (`total` stays null).
"""

import pytest

from models.client import Client
from models.opportunity import Opportunity
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


async def _customers(db_session, count):
    clients = [
        Client(organization_id=TEST_ORG_ID, code=f"C-{n:02d}", name=f"Customer {n}", client_type="company",
               status="active", owner_user_id=TEST_USER_ID)
        for n in range(1, count + 1)
    ]
    db_session.add_all(clients)
    await db_session.commit()
    return clients


async def test_customers_page_by_number_in_the_cursor_order(async_client, db_session):
    await _customers(db_session, 5)

    async def page(n):
        res = await async_client.get(f"{BASE}/clients", params={"limit": 2, "page": n})
        assert res.status_code == 200, res.text
        return res.json()

    first, second, last = await page(1), await page(2), await page(3)
    assert [c["code"] for c in first["data"]] == ["C-01", "C-02"]
    assert [c["code"] for c in second["data"]] == ["C-03", "C-04"]
    assert [c["code"] for c in last["data"]] == ["C-05"]
    assert (first["page"]["total"], first["page"]["page"], first["page"]["has_more"]) == (5, 1, True)
    assert (last["page"]["total"], last["page"]["page"], last["page"]["has_more"]) == (5, 3, False)

    past_the_end = await page(9)
    assert (past_the_end["data"], past_the_end["page"]["total"], past_the_end["page"]["has_more"]) == ([], 5, False)


async def test_without_a_page_number_the_list_still_pages_by_cursor(async_client, db_session):
    await _customers(db_session, 3)

    first = (await async_client.get(f"{BASE}/clients", params={"limit": 2})).json()
    assert first["page"]["total"] is None and first["page"]["page"] is None
    rest = (await async_client.get(f"{BASE}/clients", params={"limit": 2, "cursor": first["page"]["next_cursor"]})).json()
    assert [c["code"] for c in first["data"] + rest["data"]] == ["C-01", "C-02", "C-03"]


async def test_a_joined_list_counts_its_rows_once_and_honours_filters(async_client, db_session):
    (customer,) = await _customers(db_session, 1)
    db_session.add_all([
        Opportunity(organization_id=TEST_ORG_ID, client_id=customer.id, name=f"Deal {n}",
                    status="won" if n == 3 else "open", owner_user_id=TEST_USER_ID)
        for n in range(1, 4)
    ])
    await db_session.commit()

    everything = (await async_client.get(f"{BASE}/opportunities", params={"limit": 2, "page": 2})).json()
    assert (len(everything["data"]), everything["page"]["total"]) == (1, 3)
    still_open = (await async_client.get(f"{BASE}/opportunities", params={"page": 1, "stage": "open"})).json()
    assert still_open["page"]["total"] == 2


async def test_a_page_number_below_one_is_refused(async_client):
    res = await async_client.get(f"{BASE}/clients", params={"page": 0})
    assert res.status_code == 422
