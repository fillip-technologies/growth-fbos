"""
The users and audit log lists page by number too: `page=` answers that page of the usual order and
`page.total`; without it they page by cursor as before.
"""

import uuid

import pytest

from tests.test_sessions_and_audit import API, add_audit_entry, utc_ago
from tests.test_user_access import make_user

pytestmark = pytest.mark.asyncio


async def _get(async_client, path, **params):
    res = await async_client.get(f"{API}/{path}", params=params)
    assert res.status_code == 200, res.text
    return res.json()


async def test_the_audit_log_pages_by_number_newest_first(async_client, db_session):
    entries = [await add_audit_entry(db_session, created_at=utc_ago(hours=hours)) for hours in (5, 4, 3, 2, 1)]
    await add_audit_entry(db_session, organization_id=uuid.uuid4())  # another organization: not counted
    newest_first = [str(e.id) for e in reversed(entries)]

    first = await _get(async_client, "audit-logs", limit=2, page=1)
    last = await _get(async_client, "audit-logs", limit=2, page=3)

    assert [e["id"] for e in first["data"]] == newest_first[:2]
    assert (first["page"]["total"], first["page"]["page"], first["page"]["has_more"]) == (5, 1, True)
    assert [e["id"] for e in last["data"]] == newest_first[4:]
    assert last["page"]["has_more"] is False
    assert (await _get(async_client, "audit-logs", limit=2))["page"]["total"] is None


async def test_the_users_list_counts_what_its_filters_match(async_client, db_session):
    for n in range(3):
        await make_user(db_session, f"paged{n}@example.com")
    await make_user(db_session, "elsewhere@example.com", org_id=uuid.uuid4())

    everyone = await _get(async_client, "users", limit=100)
    paged = await _get(async_client, "users", limit=2, page=2)
    assert paged["page"]["total"] == len(everyone["data"])
    assert [u["id"] for u in paged["data"]] == [u["id"] for u in everyone["data"][2:4]]

    searched = await _get(async_client, "users", q="paged", page=1)
    assert searched["page"]["total"] == 3


async def test_a_unit_outside_the_organization_answers_an_empty_counted_page(async_client):
    res = await _get(async_client, "users", unit_id=str(uuid.uuid4()), page=1)
    assert (res["data"], res["page"]["total"], res["page"]["page"]) == ([], 0, 1)
