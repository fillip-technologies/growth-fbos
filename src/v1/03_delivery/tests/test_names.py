"""
B11: people's names on what Delivery returns. Delivery stores only ids; each response's people
are named from identity's /internal/people/names, once per request, and stay null when identity
can't answer (the request still succeeds).
"""
import uuid

import pytest

from schemas.common import UserRef
from services.identity_client import Person
from services import names as names_module
from services.names import NAMES_CHUNK, NameCache, fill_user_names, unnamed_refs
from tests.conftest import TEST_USER_ID
from tests.test_smoke import BASE, create_project, create_task, ok

pytestmark = pytest.mark.asyncio


async def test_a_task_names_who_created_does_and_checks_it(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    reviewer = people.add("Ravi")
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID), reviewer_user_id=str(reviewer.id))
    assert task["created_by"]["name"] == "Asha"
    assert task["assignee"]["name"] == "Asha"
    assert task["reviewer"]["name"] == "Ravi"

    again = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}"))
    assert (again["created_by"]["name"], again["reviewer"]["name"]) == ("Asha", "Ravi")


async def test_someone_who_left_keeps_their_name(async_client, people):
    gone = Person(id=uuid.uuid4(), name="Esha")
    people.former.append(gone)
    task = await create_task(async_client, reviewer_user_id=str(gone.id))
    assert task["reviewer"]["name"] == "Esha"


async def test_a_list_asks_identity_once(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    for _ in range(3):
        await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    names_module.name_cache.clear()  # nothing kept: the list itself asks
    people.names_calls = 0
    listed = await ok(await async_client.get(f"{BASE}/tasks"))
    assert [t["assignee"]["name"] for t in listed["data"]] == ["Asha"] * 3
    assert people.names_calls == 1


async def test_names_stay_null_when_identity_cannot_answer(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    names_module.name_cache.clear()  # nothing kept to fall back on
    people.names_unavailable = True
    again = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}"))
    assert again["assignee"] == {"id": str(TEST_USER_ID), "name": None, "avatar_url": None}


async def test_handovers_and_projects_are_named(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    project = await create_project(async_client)
    assert project["manager"]["name"] == "Asha"

    team_a, team_b = str(uuid.uuid4()), str(uuid.uuid4())
    task = await create_task(async_client, owning_unit_id=team_a)
    request = {"subject": {"type": "task.task", "id": task["id"]}, "from_unit_id": team_a, "to_unit_id": team_b, "reason": "Skills"}
    handover = await ok(await async_client.post(f"{BASE}/handovers", json=request), 201)
    assert handover["requested_by"]["name"] == "Asha"
    listed = await ok(await async_client.get(f"{BASE}/handovers"))
    assert listed["data"][0]["requested_by"]["name"] == "Asha"


async def test_a_task_without_people_does_not_ask_identity(async_client, people):
    # Created by the caller, so there is always someone; a ref-less model asks nothing.
    people.names_calls = 0
    await fill_user_names(people, uuid.uuid4(), {"nothing": [1, "two"]})
    assert people.names_calls == 0


async def test_unnamed_refs_are_found_anywhere_and_long_lists_go_in_chunks(people):
    named = UserRef(id=uuid.uuid4(), name="Already")
    deep = UserRef(id=uuid.uuid4())
    found = unnamed_refs([{"a": [named, {"b": (deep,)}]}])
    assert found == [deep]

    many = [people.add(f"P{i}") for i in range(NAMES_CHUNK + 5)]
    refs = [UserRef(id=p.id) for p in many]
    people.names_calls = 0
    await fill_user_names(people, uuid.uuid4(), refs)
    assert people.names_calls == 2
    assert [r.name for r in refs] == [p.name for p in many]


# --- Names kept for a while, so most requests ask identity nothing --------------------------


async def test_a_second_look_asks_identity_nothing(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    people.names_calls = 0
    for _ in range(3):
        again = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}"))
        assert again["assignee"]["name"] == "Asha"
    assert people.names_calls == 0  # named when it was created, kept since


async def test_kept_names_survive_identity_being_down(async_client, people):
    people.add("Asha", person_id=TEST_USER_ID)
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    people.names_unavailable = True
    assert (await ok(await async_client.get(f"{BASE}/tasks/{task['id']}")))["assignee"]["name"] == "Asha"


async def test_only_the_people_not_kept_are_asked_for(people):
    org = uuid.uuid4()
    asha, ravi = people.add("Asha"), people.add("Ravi")
    await fill_user_names(people, org, [UserRef(id=asha.id)])
    asked: list[list[uuid.UUID]] = []
    real = people.people_names

    async def spy(organization_id, user_ids):
        asked.append(list(user_ids))
        return await real(organization_id, user_ids)

    people.people_names = spy
    refs = [UserRef(id=asha.id), UserRef(id=ravi.id)]
    await fill_user_names(people, org, refs)
    assert asked == [[ravi.id]]
    assert [r.name for r in refs] == ["Asha", "Ravi"]


def test_kept_names_expire_stay_per_organization_and_are_capped(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(names_module.time, "monotonic", lambda: clock[0])
    cache = NameCache(ttl=60, size=2)
    org, other, a, b, c = (uuid.uuid4() for _ in range(5))
    cache.put(org, {a: "A"})
    assert (cache.get(org, a), cache.get(other, a)) == ("A", None)
    clock[0] += 61
    assert cache.get(org, a) is None  # expired
    cache.put(org, {a: "A", b: "B"})
    cache.put(org, {c: "C"})
    assert (cache.get(org, a), cache.get(org, b), cache.get(org, c)) == (None, "B", "C")  # the oldest went
