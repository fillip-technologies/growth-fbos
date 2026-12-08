"""GET /tasks?due_from=&due_to=: tasks due within whole days (UTC), both ends included."""
import pytest

from tests.test_smoke import BASE, create_task, ok

pytestmark = pytest.mark.asyncio


async def test_due_range_includes_both_days(async_client):
    before = await create_task(async_client, title="Before", due_at="2026-12-04T23:59:00+00:00")
    first = await create_task(async_client, title="First day", due_at="2026-12-05T00:00:00+00:00")
    last = await create_task(async_client, title="Last day", due_at="2026-12-07T23:59:59+00:00")
    after = await create_task(async_client, title="After", due_at="2026-12-08T00:00:00+00:00")
    await create_task(async_client, title="No due date")

    page = await ok(await async_client.get(f"{BASE}/tasks", params={"due_from": "2026-12-05", "due_to": "2026-12-07"}))
    assert {row["id"] for row in page["data"]} == {first["id"], last["id"]}

    only_from = await ok(await async_client.get(f"{BASE}/tasks", params={"due_from": "2026-12-08"}))
    assert {row["id"] for row in only_from["data"]} == {after["id"]}
    only_to = await ok(await async_client.get(f"{BASE}/tasks", params={"due_to": "2026-12-04"}))
    assert {row["id"] for row in only_to["data"]} == {before["id"]}


async def test_due_range_backwards_is_refused(async_client):
    response = await async_client.get(f"{BASE}/tasks", params={"due_from": "2026-12-07", "due_to": "2026-12-05"})
    assert response.status_code == 422
    assert response.json()["detail"]["details"][0]["field"] == "due_from"
