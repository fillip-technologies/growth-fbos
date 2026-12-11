"""GET /tasks/activity: who did what, newest first, on the tasks the caller may see."""
import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

TEAM = uuid.uuid4()
ASHA, RAVI = uuid.uuid4(), uuid.uuid4()


def worker(user_id: uuid.UUID, *codes: str, own_only: bool = False) -> Actor:
    return Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Worker",
        permissions=frozenset({permissions.TASK_READ, *codes}),
        own_records_only=frozenset({permissions.TASK_READ}) if own_only else frozenset(),
        member_unit_ids=frozenset({TEAM}),
    )


async def worked_task(act_as, assignee: uuid.UUID = ASHA, title: str = "Write the brief") -> dict:
    """Created by the admin for `assignee`, who starts it, hands it in and has it sent back once."""
    admin = act_as(ADMIN)
    task = await create_task(admin, title=title, task_type_code="bug", owning_unit_id=str(TEAM), assignee_user_id=str(assignee),
                             reviewer_user_id=str(TEST_USER_ID))
    doer = act_as(worker(assignee))
    task = await ok(await doer.post(f"{BASE}/tasks/{task['id']}/start", json={}, headers=if_match(task)))
    task = await ok(await doer.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))
    await ok(await act_as(ADMIN).post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "fail", "feedback": "Add the budget"}), 201)
    await ok(await act_as(worker(assignee)).post(f"{BASE}/tasks/{task['id']}/comments", json={"body": "On it"}), 201)
    return task


async def test_the_feed_says_who_did_what_newest_first(act_as):
    task = await worked_task(act_as)

    feed = await ok(await act_as(ADMIN).get(f"{BASE}/tasks/activity"))

    # The reviewer's review task (services/review_tasks.py) is in the feed too: made on hand-in,
    # done by the send-back.
    reviews = [item for item in feed["data"] if item["task"]["id"] != task["id"]]
    assert {item["task"]["title"] for item in reviews} == {"Review: Write the brief"}
    assert [item["kind"] for item in reviews] == ["completed", "assigned", "created"]
    assert reviews[0]["actor"]["id"] == str(TEST_USER_ID)
    feed = {"data": [item for item in feed["data"] if item["task"]["id"] == task["id"]]}

    kinds = [item["kind"] for item in feed["data"]]
    assert kinds == ["commented", "sent_back", "submitted", "started", "assigned", "created"]
    by_kind = {item["kind"]: item for item in feed["data"]}
    assert by_kind["sent_back"]["actor"]["id"] == str(TEST_USER_ID)
    assert (by_kind["sent_back"]["from_status"], by_kind["sent_back"]["to_status"], by_kind["sent_back"]["note"]) == (
        "submitted", "rework", "Add the budget",
    )
    assert by_kind["started"]["actor"]["id"] == str(ASHA)
    assert (by_kind["started"]["from_status"], by_kind["started"]["to_status"]) == ("assigned", "in_progress")
    assert by_kind["assigned"]["assignee"]["id"] == str(ASHA)
    assert by_kind["commented"]["note"] == "On it" and by_kind["commented"]["from_status"] is None
    assert by_kind["commented"]["actor"]["id"] == str(ASHA)
    assert all(item["task"] == {"id": task["id"], "code": task["code"], "title": "Write the brief"} for item in feed["data"])


async def test_pages_never_skip_or_repeat_an_event(act_as):
    await worked_task(act_as, title="One")
    await worked_task(act_as, RAVI, title="Two")
    admin = act_as(ADMIN)
    everything = await ok(await admin.get(f"{BASE}/tasks/activity", params={"limit": 100}))

    seen, cursor = [], None
    while True:
        page = await ok(await admin.get(f"{BASE}/tasks/activity", params={"limit": 5, **({"cursor": cursor} if cursor else {})}))
        seen += [item["id"] for item in page["data"]]
        cursor = page["page"]["next_cursor"]
        if not cursor:
            break
    # Six events on each task, three on each one's review task.
    assert seen == [item["id"] for item in everything["data"]] and len(seen) == 18


async def test_only_events_on_tasks_you_may_see(act_as):
    await worked_task(act_as, ASHA, title="Asha's")
    await worked_task(act_as, RAVI, title="Ravi's")
    asha = act_as(worker(ASHA, own_only=True))
    feed = await ok(await asha.get(f"{BASE}/tasks/activity", params={"limit": 100}))
    assert {item["task"]["title"] for item in feed["data"]} == {"Asha's"}


async def test_filters_by_person_team_and_actor(act_as):
    await worked_task(act_as, ASHA, title="Asha's")
    await worked_task(act_as, RAVI, title="Ravi's")
    admin = act_as(ADMIN)

    ravis = await ok(await admin.get(f"{BASE}/tasks/activity", params={"assignee": str(RAVI), "limit": 100}))
    assert {item["task"]["title"] for item in ravis["data"]} == {"Ravi's"}
    team = await ok(await admin.get(f"{BASE}/tasks/activity", params={"owning_unit_id": str(TEAM), "limit": 100}))
    assert len(team["data"]) == 18  # the review tasks are the team's work too
    done_by_asha = await ok(await admin.get(f"{BASE}/tasks/activity", params={"actor_user_id": str(ASHA), "limit": 100}))
    assert {item["kind"] for item in done_by_asha["data"]} == {"started", "submitted", "commented"}


async def test_someone_elses_or_a_teams_feed_needs_the_permission(act_as):
    asha = act_as(worker(ASHA))
    for params in ({"assignee": str(RAVI)}, {"owning_unit_id": str(TEAM)}, {"actor_user_id": str(RAVI)}):
        assert (await asha.get(f"{BASE}/tasks/activity", params=params)).status_code == 403
    assert (await asha.get(f"{BASE}/tasks/activity", params={"assignee": "me"})).status_code == 200
    lead = act_as(worker(RAVI, permissions.PERFORMANCE_READ))
    assert (await lead.get(f"{BASE}/tasks/activity", params={"owning_unit_id": str(TEAM)})).status_code == 200


async def test_a_bad_cursor_is_refused(act_as):
    response = await act_as(ADMIN).get(f"{BASE}/tasks/activity", params={"cursor": "not-a-cursor"})
    assert response.status_code == 422
