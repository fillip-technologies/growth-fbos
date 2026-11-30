"""
B2: a review stage names who checks it: a person, or a team's pool holding a permission. Only
they move the task on from that stage (task steps and the workflow API alike); the maker-checker
rule still applies on top; the units and people named are this company's, checked on publish.
"""
import uuid

import pytest

import permissions
from models.settings import DeliverySettings
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, FakePeopleDirectory
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import link, step
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

DESIGNER, DESIGN_CHECKER, CONTENT_CHECKER, OUTSIDER, NAMED = (uuid.uuid4() for _ in range(5))
HOME = uuid.uuid4()


def member(user_id: uuid.UUID, *unit_ids: uuid.UUID, codes=(permissions.TASK_REVIEW,)) -> Actor:
    return Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Someone",
        permissions=frozenset({permissions.TASK_READ, permissions.TASK_WRITE, *codes}),
        member_unit_ids=frozenset(unit_ids),
    )


def stages(design: uuid.UUID, content: uuid.UUID, named=None) -> list[dict]:
    return [
        {"code": "brief", "name": "Brief", "seq": 1, "stage_type": "start", "status_category": "open"},
        {"code": "design", "name": "Design", "seq": 2, "stage_type": "normal", "status_category": "in_progress"},
        {"code": "design_review", "name": "Design review", "seq": 3, "stage_type": "normal", "status_category": "in_review",
         "reviewer_selector": {"unit_id": str(design)}},
        {"code": "content_review", "name": "Content review", "seq": 4, "stage_type": "normal", "status_category": "in_review",
         "reviewer_selector": {"unit_id": str(content), **({"user_id": str(named)} if named else {})}},
        {"code": "done", "name": "Done", "seq": 5, "stage_type": "end", "status_category": "done"},
    ]


TRANSITIONS = [
    {"code": "start", "name": "Start", "from": "brief", "to": "design", "trigger_type": "manual"},
    {"code": "hand_in", "name": "Hand in", "from": "design", "to": "design_review", "trigger_type": "manual"},
    {"code": "design_ok", "name": "Design OK", "from": "design_review", "to": "content_review", "trigger_type": "manual"},
    {"code": "redo", "name": "Redo", "from": "design_review", "to": "design", "trigger_type": "manual"},
    {"code": "content_ok", "name": "Content OK", "from": "content_review", "to": "done", "trigger_type": "manual"},
]


async def publish(client, code: str, content_stages: list[dict], expect: int = 200):
    await ok(await client.post(f"{BASE}/workflow/definitions", json={"code": code, "name": code, "subject_type": "task.task"}), 201)
    await ok(await client.post(f"{BASE}/workflow/definitions/{code}/versions", json={"stages": content_stages, "transitions": TRANSITIONS}), 201)
    response = await client.post(f"{BASE}/workflow/definitions/{code}/versions/1/publish", headers={"If-Match": '"1"'})
    return await ok(response, expect) if expect < 400 else response


async def post_flow(act_as, people: FakePeopleDirectory, named=None):
    """A post type following the flow; a post in design review, made by DESIGNER."""
    design, content = people.add_unit("Design"), people.add_unit("Content")
    if named:
        people.add("Named", person_id=named)
    admin = act_as(ADMIN)
    await publish(admin, "post-flow", stages(design, content, named))
    post_type = await ok(await admin.post(f"{BASE}/task-types", json={"code": "post", "name": "Post"}), 201)
    await link(admin, post_type, "post-flow")
    task = await create_task(admin, task_type_code="post", owning_unit_id=str(HOME), assignee_user_id=str(DESIGNER))
    designer = act_as(member(DESIGNER, HOME, design, codes=()))
    task = await step(designer, task, "start")
    task = await step(designer, task, "hand_in")
    return task, design, content


async def test_only_the_stages_team_checks_it(act_as, people: FakePeopleDirectory):
    task, design, content = await post_flow(act_as, people)
    checker = task["governing_workflow"]["stage"]["checker"]
    assert (checker["unit"]["id"], checker["permission"], checker["user"]) == (str(design), permissions.TASK_REVIEW, None)

    # A content checker can't pass the design review, nor can someone outside the team who may review.
    content_checker = act_as(member(CONTENT_CHECKER, content))
    steps = {s["code"]: s for s in (await ok(await content_checker.get(f"{BASE}/tasks/{task['id']}/transitions")))["data"]}
    assert steps["design_ok"]["allowed"] is False
    assert "Only the checker of 'Design review'" in steps["design_ok"]["blocked_reasons"][0]
    assert error_code(await step(content_checker, task, "design_ok", 403)) == "NOT_STAGE_CHECKER"
    assert error_code(await step(act_as(member(OUTSIDER, uuid.uuid4())), task, "design_ok", 403)) == "NOT_STAGE_CHECKER"
    # In the team but not allowed to review: not in the pool.
    assert error_code(await step(act_as(member(OUTSIDER, design, codes=())), task, "design_ok", 403)) == "NOT_STAGE_CHECKER"

    task = await step(act_as(member(DESIGN_CHECKER, design)), task, "design_ok")
    assert task["governing_workflow"]["stage"]["code"] == "content_review"
    # ...and the reverse: the design checker can't pass the content review.
    assert error_code(await step(act_as(member(DESIGN_CHECKER, design)), task, "content_ok", 403)) == "NOT_STAGE_CHECKER"
    task = await step(act_as(member(CONTENT_CHECKER, content)), task, "content_ok")
    assert task["status"] == "done"


async def test_the_workflows_own_api_keeps_the_same_rule(act_as, people: FakePeopleDirectory):
    task, design, content = await post_flow(act_as, people)
    instance_id = task["governing_workflow"]["instance_id"]
    instance = await ok(await act_as(ADMIN).get(f"{BASE}/workflow/instances/{instance_id}"))
    outsider = member(OUTSIDER, content, codes=(permissions.TASK_REVIEW, permissions.WORKFLOW_OPERATE, permissions.WORKFLOW_READ))
    refused = await act_as(outsider).post(
        f"{BASE}/workflow/instances/{instance_id}/transitions", json={"transition_code": "design_ok"}, headers=if_match(instance)
    )
    assert (refused.status_code, error_code(refused)) == (403, "NOT_STAGE_CHECKER")


async def test_a_named_checker_or_the_pool(act_as, people: FakePeopleDirectory):
    task, design, content = await post_flow(act_as, people, named=NAMED)
    task = await step(act_as(member(DESIGN_CHECKER, design)), task, "design_ok")
    assert task["governing_workflow"]["stage"]["checker"]["user"]["id"] == str(NAMED)
    # The named person checks it without being in the team or holding the permission.
    task = await step(act_as(member(NAMED, codes=())), task, "content_ok")
    assert task["status"] == "done"


async def test_the_pool_member_who_did_the_work_is_still_refused(act_as, people: FakePeopleDirectory, db_session):
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, maker_checker=True))
    await db_session.commit()
    task, design, content = await post_flow(act_as, people)
    # DESIGNER is in the design team and may review, but did the design.
    refused = await step(act_as(member(DESIGNER, HOME, design)), task, "design_ok", 403)
    assert error_code(refused) == "MAKER_CHECKER_REQUIRED"


async def test_publishing_checks_the_checkers(act_as, people: FakePeopleDirectory):
    admin = act_as(ADMIN)
    content = people.add_unit("Content")
    foreign = await publish(admin, "foreign-flow", stages(uuid.uuid4(), content), expect=422)
    assert error_code(foreign) == "WORKFLOW_VERSION_INVALID"
    assert "CHECKER_UNIT_INVALID" in foreign.text

    on_work_stage = stages(content, content)
    on_work_stage[1]["reviewer_selector"] = {"unit_id": str(content)}
    refused = await publish(admin, "odd-flow", on_work_stage, expect=422)
    assert "CHECKER_ON_WORK_STAGE" in refused.text

    stranger = await publish(admin, "stranger-flow", stages(content, content, named=uuid.uuid4()), expect=422)
    assert "CHECKER_PERSON_INVALID" in stranger.text

    people.units_unavailable = True
    down = await publish(admin, "down-flow", stages(content, content), expect=503)
    assert error_code(down) == "ORG_UNITS_UNAVAILABLE"
