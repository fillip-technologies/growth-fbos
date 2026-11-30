"""
B7: with `rework_to_previous` on, work sent back to a workflow stage someone already did goes
back to them (if they are still active and may have that team's work); otherwise, and with
the setting off, it is given out as before.
"""
import uuid

import pytest

from models.settings import DeliverySettings
from tests.conftest import TEST_ORG_ID, FakePeopleDirectory
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import link, person, publish, step
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

DEV, QA = uuid.uuid4(), uuid.uuid4()
DEVELOPER, TESTER = uuid.uuid4(), uuid.uuid4()
STAGES = [
    {"code": "todo", "name": "To do", "seq": 1, "stage_type": "start", "status_category": "open"},
    {"code": "build", "name": "Build", "seq": 2, "stage_type": "normal", "status_category": "in_progress",
     "owner_unit_selector": {"unit_id": str(DEV)}},
    {"code": "test", "name": "Test", "seq": 3, "stage_type": "normal", "status_category": "in_review",
     "owner_unit_selector": {"unit_id": str(QA)}},
    {"code": "done", "name": "Done", "seq": 4, "stage_type": "end", "status_category": "done"},
]
TRANSITIONS = [
    {"code": "start", "name": "Start", "from": "todo", "to": "build", "trigger_type": "manual"},
    {"code": "built", "name": "Built", "from": "build", "to": "test", "trigger_type": "manual"},
    {"code": "failed", "name": "Failed", "from": "test", "to": "build", "trigger_type": "manual"},
    {"code": "passed", "name": "Passed", "from": "test", "to": "done", "trigger_type": "manual"},
]


async def settings(db_session, **values) -> None:
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, **values))
    await db_session.commit()


async def failed_once(act_as) -> dict:
    """A feature DEVELOPER built, sent to QA, taken by TESTER and failed back to Build."""
    admin = act_as(ADMIN)
    await publish(admin, "qa-flow", stages=STAGES, transitions=TRANSITIONS)
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "feature_qa", "name": "Feature"}), 201)
    await link(admin, kind, "qa-flow")
    task = await create_task(admin, task_type_code="feature_qa", owning_unit_id=str(DEV))
    task = await step(admin, task, "start")
    task = await ok(await admin.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(DEVELOPER)}, headers=if_match(task)))
    task = await step(act_as(person(DEVELOPER)), task, "built")
    assert (task["owning_unit"]["id"], task["assignee"]) == (str(QA), None)
    admin = act_as(ADMIN)
    task = await ok(await admin.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(TESTER)}, headers=if_match(task)))
    return await step(admin, task, "failed")


async def test_rework_goes_back_to_who_built_it(act_as, db_session, people: FakePeopleDirectory):
    people.add("Dev", DEV, person_id=DEVELOPER)
    await settings(db_session, rework_to_previous=True)
    task = await failed_once(act_as)
    assert (task["owning_unit"]["id"], task["assignee"]["id"], task["status"]) == (str(DEV), str(DEVELOPER), "in_progress")
    assert task["governing_workflow"]["stage"]["code"] == "build"


async def test_with_the_setting_off_rework_waits_in_the_teams_queue(act_as, people: FakePeopleDirectory):
    people.add("Dev", DEV, person_id=DEVELOPER)
    task = await failed_once(act_as)
    assert (task["owning_unit"]["id"], task["assignee"], task["status"]) == (str(DEV), None, "open")


async def test_someone_who_left_does_not_get_it_back(act_as, db_session):
    await settings(db_session, rework_to_previous=True)
    task = await failed_once(act_as)  # DEVELOPER isn't an active person
    assert task["assignee"] is None


async def test_someone_no_longer_in_the_team_does_not_get_it_back(act_as, db_session, people: FakePeopleDirectory):
    # Team-only assignment: only DEV's people may be given its work.
    developer = people.add("Dev", DEV, person_id=DEVELOPER)
    await settings(db_session, rework_to_previous=True, team_assignment_only=True)
    admin = act_as(ADMIN)
    await publish(admin, "qa-flow", stages=STAGES, transitions=TRANSITIONS)
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "feature_qa", "name": "Feature"}), 201)
    await link(admin, kind, "qa-flow")
    task = await create_task(admin, task_type_code="feature_qa", owning_unit_id=str(DEV))
    task = await step(admin, task, "start")
    task = await ok(await admin.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(DEVELOPER)}, headers=if_match(task)))
    task = await step(act_as(person(DEVELOPER)), task, "built")
    people.leave(developer, DEV)  # moved to another team before the rework came back
    task = await step(act_as(ADMIN), task, "failed")
    assert (task["owning_unit"]["id"], task["assignee"]) == (str(DEV), None)


async def test_the_setting_is_read_and_changed(act_as):
    admin = act_as(ADMIN)
    current = await ok(await admin.get(f"{BASE}/settings"))
    assert current["rework_to_previous"] is False
    changed = await ok(await admin.patch(f"{BASE}/settings", json={"rework_to_previous": True}, headers={"If-Match": f'"{current["version"]}"'}))
    assert changed["rework_to_previous"] is True
