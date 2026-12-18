"""GET /tasks/{id}/edits: each edit of a task's details is logged with who, when, and old and new values."""
import pytest

from tests.test_smoke import BASE, create_task, if_match, ok
from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def edit(client, task: dict, **changes) -> dict:
    return await ok(await client.patch(f"{BASE}/tasks/{task['id']}", json=changes, headers=if_match(task)))


async def test_each_edit_is_logged_with_old_and_new_values(async_client):
    task = await create_task(async_client)
    original_title, original_priority = task["title"], task["priority"]

    task = await edit(async_client, task, title="Write the copy", priority="p1")
    task = await edit(async_client, task, due_at="2026-12-30T10:00:00Z", attributes={"note": "first"})
    task = await edit(async_client, task, title="Write the copy")  # nothing changed: nothing logged

    log = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}/edits"))

    assert len(log["data"]) == 2
    first, second = log["data"]
    assert first["by"]["id"] == str(TEST_USER_ID) and first["at"]
    assert {c["field"]: (c["from"], c["to"]) for c in first["changes"]} == {
        "title": (original_title, "Write the copy"),
        "priority": (original_priority, "p1"),
    }
    by_field = {c["field"]: c for c in second["changes"]}
    assert set(by_field) == {"due_at", "attributes.note"}
    assert by_field["due_at"]["from"] is None and by_field["due_at"]["to"].startswith("2026-12-30T10:00:00")
    assert (by_field["attributes.note"]["from"], by_field["attributes.note"]["to"]) == (None, "first")
