"""
B1: maker-checker. With the organization's `maker_checker` setting on, nobody checks work they
did (named reviewer, manager or anyone holding the review permission alike), a team task's
reviewer can't be its assignee, and a team task with a named reviewer always goes for review.
With it off, everything works as before.
"""
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from models.settings import DeliverySettings
from models.task import Task
from models.task_assignment import TaskAssignment
from models.task_template import TaskType
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import DEVELOPER, REVIEWER, WORKER, followed_task, person, setup_bug_flow, step
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

MANAGER, OTHER_MANAGER = uuid.uuid4(), uuid.uuid4()
REVIEWING = (permissions.TASK_REVIEW, permissions.TASK_WRITE)


async def review_rules_on(db_session: AsyncSession) -> None:
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, maker_checker=True))
    await db_session.commit()


async def team_task(db_session: AsyncSession, status: str, assignee=None, reviewer=None, requires_review=True) -> Task:
    task_type = TaskType(
        organization_id=TEST_ORG_ID, code=f"type-{uuid.uuid4().hex[:8]}", name="Task", category="general",
        requires_review=requires_review,
    )
    db_session.add(task_type)
    await db_session.flush()
    task = Task(
        organization_id=TEST_ORG_ID, code=f"TSK-{uuid.uuid4().hex[:8]}", title="Write the report",
        task_type_id=task_type.id, status=status, priority="p3", owning_unit_id=uuid.uuid4(),
        assignee_user_id=assignee, reviewer_user_id=reviewer, created_by=uuid.uuid4(), version=1,
    )
    db_session.add(task)
    await db_session.commit()
    return task


async def review(client, task: Task, expect: int = 201, result: str = "pass"):
    response = await client.post(f"{BASE}/tasks/{task.id}/reviews", json={"result": result, "feedback": "Checked"})
    return await ok(response, expect) if expect < 400 else response


# --- A task reviewed on its own --------------------------------------------------------------


async def test_with_the_setting_off_a_reviewer_may_pass_their_own_work_as_before(act_as, db_session):
    task = await team_task(db_session, "submitted", assignee=MANAGER)
    await review(act_as(person(MANAGER, *REVIEWING)), task)


async def test_nobody_passes_their_own_work(act_as, db_session):
    await review_rules_on(db_session)
    task = await team_task(db_session, "submitted", assignee=MANAGER, reviewer=REVIEWER)
    refused = await review(act_as(person(MANAGER, *REVIEWING)), task, 403)
    assert error_code(refused) == "MAKER_CHECKER_REQUIRED"
    passed = await review(act_as(person(REVIEWER)), task)
    assert (passed["reviewer"]["id"], passed["maker"]["id"]) == (str(REVIEWER), str(MANAGER))


async def test_a_manager_who_worked_on_it_earlier_is_refused_and_another_is_not(act_as, db_session):
    await review_rules_on(db_session)
    task = await team_task(db_session, "submitted", assignee=WORKER)
    db_session.add(TaskAssignment(task_id=task.id, user_id=MANAGER, assignment_role="assignee", assigned_by=MANAGER))
    await db_session.commit()
    assert error_code(await review(act_as(person(MANAGER, *REVIEWING)), task, 403)) == "MAKER_CHECKER_REQUIRED"
    await review(act_as(person(OTHER_MANAGER, *REVIEWING)), task)


# --- Who may be a team task's reviewer --------------------------------------------------------


async def test_a_team_tasks_reviewer_cannot_be_its_assignee(act_as, db_session):
    admin = act_as(ADMIN)
    # Off: allowed, as before.
    await create_task(admin, assignee_user_id=str(WORKER), reviewer_user_id=str(WORKER))
    await review_rules_on(db_session)

    refused = await admin.post(
        f"{BASE}/tasks",
        json={"title": "Report", "task_type_code": "task", "owning_unit_id": str(uuid.uuid4()),
              "assignee_user_id": str(WORKER), "reviewer_user_id": str(WORKER)},
    )
    assert (refused.status_code, error_code(refused)) == (422, "REVIEWER_NOT_ALLOWED")

    task = await create_task(admin, reviewer_user_id=str(REVIEWER))
    assigned = await admin.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(REVIEWER)}, headers=if_match(task))
    assert (assigned.status_code, error_code(assigned)) == (422, "REVIEWER_NOT_ALLOWED")
    claimed = await act_as(person(REVIEWER)).post(f"{BASE}/tasks/{task['id']}/claim", headers=if_match(task))
    assert (claimed.status_code, error_code(claimed)) == (422, "REVIEWER_NOT_ALLOWED")


async def test_a_team_task_with_a_named_reviewer_goes_to_them(act_as, db_session):
    worker = act_as(person(WORKER))
    # Off: a kind that needs no review finishes on hand-in, even with a reviewer named (as before).
    plain = await team_task(db_session, "in_progress", assignee=WORKER, reviewer=REVIEWER, requires_review=False)
    done = await ok(await worker.post(f"{BASE}/tasks/{plain.id}/submit", json={}, headers={"If-Match": '"1"'}))
    assert done["status"] == "done"

    await review_rules_on(db_session)
    named = await team_task(db_session, "in_progress", assignee=WORKER, reviewer=REVIEWER, requires_review=False)
    handed_in = await ok(await worker.post(f"{BASE}/tasks/{named.id}/submit", json={}, headers={"If-Match": '"1"'}))
    assert handed_in["status"] == "submitted"
    unnamed = await team_task(db_session, "in_progress", assignee=WORKER, requires_review=False)
    finished = await ok(await worker.post(f"{BASE}/tasks/{unnamed.id}/submit", json={}, headers={"If-Match": '"1"'}))
    assert finished["status"] == "done"


# --- A workflow's review stage ----------------------------------------------------------------


async def to_review(act_as) -> dict:
    """A defect taken by WORKER in triage, fixed by DEVELOPER, handed in for review."""
    admin = act_as(ADMIN)
    task = await followed_task(admin, assignee_user_id=str(WORKER), reviewer_user_id=str(REVIEWER))
    task = await step(act_as(person(WORKER)), task, "accept")
    admin = act_as(ADMIN)
    task = await ok(await admin.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(DEVELOPER)}, headers=if_match(task)))
    task = await step(act_as(person(DEVELOPER)), task, "submit")
    assert task["status"] == "in_review"
    return task


async def test_whoever_did_the_stages_cannot_pass_the_review_stage(act_as, db_session):
    admin = act_as(ADMIN)
    await setup_bug_flow(admin)
    await review_rules_on(db_session)
    task = await to_review(act_as)

    developer = act_as(person(DEVELOPER, *REVIEWING))
    steps = {s["code"]: s for s in (await ok(await developer.get(f"{BASE}/tasks/{task['id']}/transitions")))["data"]}
    assert steps["approve"]["allowed"] is False
    assert "someone else must check it" in " ".join(steps["approve"]["blocked_reasons"])
    assert error_code(await step(developer, task, "approve", 403)) == "MAKER_CHECKER_REQUIRED"
    # Whoever took it through triage did work on it too.
    assert error_code(await step(act_as(person(WORKER, *REVIEWING)), task, "approve", 403)) == "MAKER_CHECKER_REQUIRED"

    # The workflow's own API refuses the same.
    instance_id = task["governing_workflow"]["instance_id"]
    instance = await ok(await act_as(ADMIN).get(f"{BASE}/workflow/instances/{instance_id}"))
    direct = await act_as(person(DEVELOPER, *REVIEWING, permissions.WORKFLOW_OPERATE, permissions.WORKFLOW_READ)).post(
        f"{BASE}/workflow/instances/{instance_id}/transitions", json={"transition_code": "approve"}, headers=if_match(instance),
    )
    assert (direct.status_code, error_code(direct)) == (403, "MAKER_CHECKER_REQUIRED")

    task = await step(act_as(person(REVIEWER)), task, "approve")
    assert task["status"] == "done"


async def test_a_later_review_checks_only_the_work_since_the_last_one(act_as, db_session):
    admin = act_as(ADMIN)
    await setup_bug_flow(admin)
    await review_rules_on(db_session)
    task = await to_review(act_as)
    task = await step(act_as(person(REVIEWER)), task, "send_back")
    task = await step(act_as(person(DEVELOPER)), task, "submit")
    # Since the send-back only the developer worked on it: whoever took it through triage
    # (before the first review) may check this round; the developer still may not.
    assert error_code(await step(act_as(person(DEVELOPER, *REVIEWING)), task, "approve", 403)) == "MAKER_CHECKER_REQUIRED"
    task = await step(act_as(person(WORKER, *REVIEWING)), task, "approve")
    assert task["status"] == "done"


async def test_with_the_setting_off_the_review_stage_works_as_before(act_as):
    admin = act_as(ADMIN)
    await setup_bug_flow(admin)
    task = await to_review(act_as)
    task = await step(act_as(person(DEVELOPER, *REVIEWING)), task, "approve")
    assert task["status"] == "done"


async def test_the_setting_is_read_and_changed_like_the_others(act_as):
    admin = act_as(ADMIN)
    current = await ok(await admin.get(f"{BASE}/settings"))
    assert current["maker_checker"] is False
    changed = await ok(await admin.patch(f"{BASE}/settings", json={"maker_checker": True}, headers={"If-Match": f'"{current["version"]}"'}))
    assert changed["maker_checker"] is True
