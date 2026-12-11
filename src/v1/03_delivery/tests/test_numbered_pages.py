"""
Task and project lists page by number too: `page=` answers that page of the usual order (newest
first) and `page.total`; without it they page by cursor as before.
"""

import pytest

from tests.test_smoke import BASE, create_project, create_task, ok

pytestmark = pytest.mark.asyncio


async def _ids_by_page(client, path, pages, **params):
    answers = [await ok(await client.get(f"{BASE}/{path}", params={"limit": 2, "page": n} | params)) for n in pages]
    return [[row["id"] for row in answer["data"]] for answer in answers], answers


async def test_tasks_page_by_number_in_the_order_the_cursor_walks(async_client):
    for n in range(5):
        await create_task(async_client, title=f"Task {n}")
    everything = [t["id"] for t in (await ok(await async_client.get(f"{BASE}/tasks", params={"limit": 100})))["data"]]

    pages, answers = await _ids_by_page(async_client, "tasks", (1, 2, 3))

    assert pages == [everything[0:2], everything[2:4], everything[4:5]]
    assert [a["page"]["total"] for a in answers] == [5, 5, 5]
    assert [a["page"]["page"] for a in answers] == [1, 2, 3]
    assert [a["page"]["has_more"] for a in answers] == [True, True, False]


async def test_the_count_follows_the_filters_and_cursor_paging_is_unchanged(async_client):
    await create_task(async_client, title="Copy", priority="p1")
    await create_task(async_client, title="Images", priority="p4")

    high = await ok(await async_client.get(f"{BASE}/tasks", params={"page": 1, "priority": "p1"}))
    assert high["page"]["total"] == 1
    by_cursor = await ok(await async_client.get(f"{BASE}/tasks", params={"limit": 1}))
    assert by_cursor["page"]["total"] is None and by_cursor["page"]["next_cursor"]


async def test_projects_page_by_number(async_client):
    for n in range(3):
        await create_project(async_client, name=f"Project {n}")

    pages, answers = await _ids_by_page(async_client, "work-units", (1, 2))

    assert [len(ids) for ids in pages] == [2, 1]
    assert answers[0]["page"]["total"] == 3
    assert not set(pages[0]) & set(pages[1])
