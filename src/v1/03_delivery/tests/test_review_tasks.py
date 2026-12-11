"""
A review is a task of the reviewer's (services/review_tasks.py): made when a task goes for review,
done when they pass it or send it back (each round its own task), credited to whoever reviewed,
cancelled when the task no longer waits for review, never handed in by hand, and switchable per
company (automatic task `delivery.task.review`).
"""
import uuid

import pytest
from sqlalchemy import select

import permissions
from models.task import Task
from services.identity_client import Actor
from services.review_tasks import backfill_review_tasks
from tests.conftest import TEST_ORG_ID, TEST_USER_ID, FakePeopleDirectory
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_task, if_match, ok
from tests.test_stage_checker import member, post_flow, publish, stages, step
from tests.test_task_workflows import link

pytestmark = pytest.mark.asyncio

TEAM = uuid.uuid4()
MAKER, LEAD = uuid.uuid4(), uuid.uuid4()
REVIEW = "delivery.task.review"


def worker(user_id: uuid.UUID, *codes: str) -> Actor:
    return Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Worker",
        permissions=frozenset({permissions.TASK_READ, *codes}), member_unit_ids=frozenset({TEAM}),
    )


async def handed_in(act_as, reviewer: uuid.UUID = TEST_USER_ID, title: str = "Write the brief") -> dict:
    """A bug for MAKER, reviewed by `reviewer`, started and handed in."""
    task = await create_task(
        act_as(ADMIN), title=title, task_type_code="bug", owning_unit_id=str(TEAM),
        assignee_user_id=str(MAKER), reviewer_user_id=str(reviewer),
    )
    maker = act_as(worker(MAKER))
    task = await ok(await maker.post(f"{BASE}/tasks/{task['id']}/start", json={}, headers=if_match(task)))
    return await ok(await maker.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))


async def hand_in_again(act_as, task: dict) -> dict:
    maker = act_as(worker(MAKER))
    task = await ok(await maker.get(f"{BASE}/tasks/{task['id']}"))
    task = await ok(await maker.post(f"{BASE}/tasks/{task['id']}/start", json={}, headers=if_match(task)))
    return await ok(await maker.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))


async def review_tasks(client, task: dict) -> list[dict]:
    """The review tasks checking `task`, oldest first."""
    found = await ok(await client.get(f"{BASE}/tasks", params={"limit": 100}))
    rows = [t for t in found["data"] if t["attributes"].get("review_of") == task["id"]]
    return sorted(rows, key=lambda t: (t["attributes"].get("review_round") or 0, t["created_at"]))


async def test_handing_in_gives_the_reviewer_a_task(act_as):
    task = await handed_in(act_as)

    mine = await ok(await act_as(ADMIN).get(f"{BASE}/tasks", params={"assignee": "me"}))
    [review] = [t for t in mine["data"] if t["attributes"].get("automatic_event") == REVIEW]
    assert review["title"] == "Review: Write the brief"
    assert review["status"] == "assigned" and review["assignee"]["id"] == str(TEST_USER_ID)
    assert review["subject"]["type"] == "delivery.task" and review["subject"]["id"] == task["id"]
    assert review["attributes"]["review_of_code"] == task["code"] and review["attributes"]["review_round"] == 1
    assert review["owning_unit"]["id"] == str(TEAM)
    assert review["work_unit_id"] is None
    assert review["created_by"] is None and review["due_at"] is not None


async def test_passing_it_closes_the_review_task(act_as):
    task = await handed_in(act_as)
    await ok(await act_as(ADMIN).post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)

    [review] = await review_tasks(act_as(ADMIN), task)
    assert review["status"] == "done" and review["attributes"]["outcome"] == "passed"
    assert review["assignee"]["id"] == str(TEST_USER_ID)
    done = await ok(await act_as(ADMIN).get(f"{BASE}/tasks", params={"assignee": "me", "status": "done"}))
    assert review["id"] in {t["id"] for t in done["data"]}


async def test_each_round_is_its_own_review_task(act_as):
    task = await handed_in(act_as)
    admin = act_as(ADMIN)
    await ok(await admin.post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "fail", "feedback": "Add the budget"}), 201)

    [first] = await review_tasks(admin, task)
    assert first["status"] == "done" and first["attributes"]["outcome"] == "sent_back"

    task = await hand_in_again(act_as, task)
    admin = act_as(ADMIN)  # act_as switches who every client is
    first, second = await review_tasks(admin, task)
    assert first["status"] == "done"
    assert second["status"] == "assigned" and second["attributes"]["review_round"] == 2

    await ok(await admin.post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)
    assert [t["attributes"]["outcome"] for t in await review_tasks(admin, task)] == ["sent_back", "passed"]


async def test_whoever_reviews_it_gets_the_credit(act_as):
    task = await handed_in(act_as)
    lead = act_as(worker(LEAD, permissions.TASK_REVIEW))
    await ok(await lead.post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)

    [review] = await review_tasks(act_as(ADMIN), task)
    assert review["status"] == "done" and review["assignee"]["id"] == str(LEAD)


async def test_cancelling_the_task_cancels_its_review(act_as):
    task = await handed_in(act_as)
    admin = act_as(ADMIN)
    await ok(await admin.post(f"{BASE}/tasks/{task['id']}/cancel", json={"reason": "Not needed"}, headers=if_match(task)))

    [review] = await review_tasks(admin, task)
    assert review["status"] == "cancelled" and review["attributes"]["outcome"] == "cancelled"


async def test_a_new_reviewer_takes_over_the_review_task(act_as, people: FakePeopleDirectory):
    task = await handed_in(act_as)
    people.add("Lead", person_id=LEAD)
    admin = act_as(ADMIN)
    response = await admin.post(
        f"{BASE}/tasks/{task['id']}/assign",
        json={"assignee_user_id": str(MAKER), "reviewer_user_id": str(LEAD)}, headers=if_match(task),
    )
    await ok(response)

    [review] = await review_tasks(admin, task)
    assert review["status"] == "assigned" and review["assignee"]["id"] == str(LEAD)


async def test_a_review_task_is_never_handed_in_by_hand(act_as):
    await handed_in(act_as)
    admin = act_as(ADMIN)
    mine = await ok(await admin.get(f"{BASE}/tasks", params={"assignee": "me"}))
    [review] = [t for t in mine["data"] if t["attributes"].get("automatic_event") == REVIEW]
    review = await ok(await admin.post(f"{BASE}/tasks/{review['id']}/start", json={}, headers=if_match(review)))

    response = await admin.post(f"{BASE}/tasks/{review['id']}/submit", json={}, headers=if_match(review))
    assert response.status_code == 409 and error_code(response) == "REVIEW_TASK_CLOSES_ITSELF"


async def test_no_reviewer_no_review_task(act_as, db_session):
    task = await create_task(act_as(ADMIN), task_type_code="task", owning_unit_id=str(TEAM), assignee_user_id=str(MAKER))
    maker = act_as(worker(MAKER))
    task = await ok(await maker.post(f"{BASE}/tasks/{task['id']}/start", json={}, headers=if_match(task)))
    task = await ok(await maker.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))

    assert task["status"] == "done"
    made = (await db_session.execute(select(Task).where(Task.link_key.like(f"{REVIEW}:%")))).scalars().all()
    assert made == []


async def test_a_company_can_switch_review_tasks_off(act_as):
    admin = act_as(ADMIN)
    current = await ok(await admin.get(f"{BASE}/settings"))
    await ok(await admin.patch(
        f"{BASE}/settings", json={"automatic_tasks": {REVIEW: {"enabled": False}}},
        headers={"If-Match": f'"{current["version"]}"'},
    ))
    task = await handed_in(act_as)

    assert task["status"] == "submitted"
    assert await review_tasks(act_as(ADMIN), task) == []


async def test_a_workflow_stage_that_names_its_checker_gives_them_the_review(act_as, people: FakePeopleDirectory):
    named = uuid.uuid4()
    # Design review is checked by a team's pool (nobody to give a task to); content review names a person.
    task, design, content = await post_flow(act_as, people, named=named)
    admin = act_as(ADMIN)
    assert await review_tasks(admin, task) == []

    checker = act_as(member(uuid.uuid4(), design))
    task = await step(checker, task, "design_ok")
    [review] = await review_tasks(act_as(ADMIN), task)
    assert review["status"] == "assigned" and review["assignee"]["id"] == str(named)

    task = await step(act_as(member(named, content)), task, "content_ok")
    assert task["status"] == "done"
    [review] = await review_tasks(act_as(ADMIN), task)
    assert review["status"] == "done" and review["attributes"]["outcome"] == "passed"
    assert review["assignee"]["id"] == str(named)


# --- Back-fill of reviews done before review tasks existed ---------------------------------


async def switch_off(act_as) -> None:
    admin = act_as(ADMIN)
    current = await ok(await admin.get(f"{BASE}/settings"))
    await ok(await admin.patch(
        f"{BASE}/settings", json={"automatic_tasks": {REVIEW: {"enabled": False}}},
        headers={"If-Match": f'"{current["version"]}"'},
    ))


async def test_backfill_turns_past_reviews_into_done_review_tasks(act_as, db_session):
    await switch_off(act_as)  # as before review tasks existed
    task = await handed_in(act_as)
    await ok(await act_as(ADMIN).post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "fail", "feedback": "Add the budget"}), 201)
    task = await hand_in_again(act_as, task)
    await ok(await act_as(ADMIN).post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)
    assert await review_tasks(act_as(ADMIN), task) == []

    report = await backfill_review_tasks(db_session, TEST_ORG_ID)
    assert (report.reviews_found, report.created, report.already_recorded) == (2, 2, 0)
    assert report.by_reviewer == {TEST_USER_ID: 2}
    made = (await db_session.execute(select(Task).where(Task.link_key.like(f"{REVIEW}:%")))).scalars().all()
    assert made == []  # report only: nothing written

    await backfill_review_tasks(db_session, TEST_ORG_ID, apply=True)
    await db_session.commit()
    listed = await ok(await act_as(ADMIN).get(f"{BASE}/tasks", params={"assignee": "me", "status": "done", "limit": 100}))
    reviews = sorted(
        (t for t in listed["data"] if t["attributes"].get("review_of") == task["id"]), key=lambda t: t["completed_at"]
    )
    assert [t["attributes"]["outcome"] for t in reviews] == ["sent_back", "passed"]
    assert all(t["title"] == "Review: Write the brief" and t["due_at"] is None for t in reviews)
    assert reviews[0]["code"] < reviews[1]["code"]  # codes follow the dates

    again = await backfill_review_tasks(db_session, TEST_ORG_ID, apply=True)
    assert (again.created, again.already_recorded) == (0, 2)


async def test_backfill_skips_reviews_that_already_have_their_task(act_as, db_session):
    task = await handed_in(act_as)  # review tasks on: the pass closes a live review task
    await ok(await act_as(ADMIN).post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)

    report = await backfill_review_tasks(db_session, TEST_ORG_ID, apply=True)
    assert (report.reviews_found, report.created, report.already_recorded) == (1, 0, 1)
    assert len(await review_tasks(act_as(ADMIN), task)) == 1


async def test_backfill_counts_workflow_review_stages(act_as, people: FakePeopleDirectory, db_session):
    task, design, content = await post_flow(act_as, people)  # design review: a team's pool, no live task
    checker_id = uuid.uuid4()
    task = await step(act_as(member(checker_id, design)), task, "design_ok")

    report = await backfill_review_tasks(db_session, TEST_ORG_ID, apply=True)
    assert report.created == 1 and report.by_reviewer == {checker_id: 1}
    [review] = await review_tasks(act_as(ADMIN), task)
    assert review["status"] == "done" and review["assignee"]["id"] == str(checker_id)
    assert review["attributes"]["outcome"] == "passed"


async def test_a_stage_checked_by_a_pool_gives_no_review_task_even_to_the_tasks_reviewer(act_as, people: FakePeopleDirectory):
    design, content = people.add_unit("Design"), people.add_unit("Content")
    people.add("Reviewer", person_id=LEAD)
    admin = act_as(ADMIN)
    await publish(admin, "pool-flow", stages(design, content))
    post_type = await ok(await admin.post(f"{BASE}/task-types", json={"code": "post", "name": "Post"}), 201)
    await link(admin, post_type, "pool-flow")
    task = await create_task(
        admin, task_type_code="post", owning_unit_id=str(TEAM), assignee_user_id=str(MAKER), reviewer_user_id=str(LEAD),
    )
    designer = act_as(member(MAKER, TEAM, codes=()))
    task = await step(designer, task, "start")
    task = await step(designer, task, "hand_in")

    assert task["status"] == "in_review"
    assert await review_tasks(act_as(ADMIN), task) == []  # only the Design pool may move it on
