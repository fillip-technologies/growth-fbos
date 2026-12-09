"""
Running workflows (on tasks: projects no longer run them): conditions and exit criteria hold a
transition back, stages create their tasks (and wait for the required ones), and approval steps
wait for a decision.
"""
import logging
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.task_template import TaskTemplate
from models.work_unit_template import WorkTemplate
from models.workflow_definition import WorkflowDefinition
from services.builtins import BUILTIN_TASK_TYPE_IDS, BUILTIN_WORK_UNIT_TYPE_IDS
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, ONE_MILESTONE, create_project, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

STAGES = [
    {"code": "intake", "name": "Intake", "seq": 1, "stage_type": "start"},
    {"code": "build", "name": "Build", "seq": 2, "stage_type": "normal"},
    {"code": "done", "name": "Done", "seq": 3, "stage_type": "end"},
]


def flow(**intake_extras) -> dict:
    return {"stages": [{**STAGES[0], **intake_extras}, *STAGES[1:]], "transitions": []}


async def publish(client, code: str, content: dict) -> None:
    await ok(await client.post(f"{BASE}/workflow/definitions", json={"code": code, "name": code.title(), "subject_type": "task.task"}), 201)
    await ok(await client.post(f"{BASE}/workflow/definitions/{code}/versions", json=content), 201)
    await ok(await client.post(f"{BASE}/workflow/definitions/{code}/versions/1/publish", headers={"If-Match": '"1"'}))


async def start(client, code: str, task: dict, context=None) -> dict:
    body = {"definition_code": code, "subject": {"type": "task.task", "id": task["id"]}, **({"context": context} if context else {})}
    return await ok(await client.post(f"{BASE}/workflow/instances", json=body), 201)


def transition(code: str, source: str, target: str, **extras) -> dict:
    return {"code": code, "name": code.title(), "from": source, "to": target, "trigger_type": "manual", **extras}


async def test_conditions_and_exit_criteria_hold_a_transition_back(async_client):
    content = flow(exit_criteria={"!!": [{"var": "brief_signed"}]})
    content["transitions"] = [
        transition("accept", "intake", "build", condition={">=": [{"var": "budget"}, 1000]}),
        transition("finish", "build", "done"),
    ]
    await publish(async_client, "gated", content)
    instance = await start(async_client, "gated", await create_task(async_client), context={"budget": 500})

    [accept] = (await ok(await async_client.get(f"{BASE}/workflow/instances/{instance['id']}/transitions")))["data"]
    assert accept["allowed"] is False
    assert accept["blocked_reasons"] == ["Its conditions aren't met", "'Intake' isn't finished: its exit criteria aren't met"]

    path = f"{BASE}/workflow/instances/{instance['id']}/transitions"
    refused = await async_client.post(path, json={"transition_code": "accept", "context_patch": {"budget": 5000}}, headers=if_match(instance))
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "TRANSITION_CONDITION_FAILED")

    moved = await ok(
        await async_client.post(path, json={"transition_code": "accept", "context_patch": {"budget": 5000, "brief_signed": True}}, headers=if_match(instance))
    )
    assert [s["stage_code"] for s in moved["instance"]["current_stages"]] == ["build"]
    assert moved["instance"]["context"] == {"budget": 5000, "brief_signed": True}


async def test_publishing_checks_operators_and_task_templates(async_client):
    content = flow(task_templates=[{"task_template_code": "MISSING"}])
    content["transitions"] = [transition("accept", "intake", "build", condition={"regex": ["a", "b"]}), transition("finish", "build", "done")]
    await ok(await async_client.post(f"{BASE}/workflow/definitions", json={"code": "broken", "name": "Broken", "subject_type": "task.task"}), 201)
    await ok(await async_client.post(f"{BASE}/workflow/definitions/broken/versions", json=content), 201)

    validation = await ok(await async_client.post(f"{BASE}/workflow/definitions/broken/versions/1/validate"))
    assert {e["code"] for e in validation["errors"]} == {"UNKNOWN_OPERATOR", "UNKNOWN_TASK_TEMPLATE"}
    refused = await async_client.post(f"{BASE}/workflow/definitions/broken/versions/1/publish", headers={"If-Match": '"1"'})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "WORKFLOW_VERSION_INVALID")


async def test_entering_a_stage_creates_its_tasks_and_waits_for_the_required_ones(async_client, db_session: AsyncSession):
    db_session.add(TaskTemplate(
        organization_id=TEST_ORG_ID, task_type_id=BUILTIN_TASK_TYPE_IDS["task"], code="BRIEF",
        title_template="Write the brief", checklist=[{"text": "Agree scope", "mandatory": True}], default_priority="p2",
    ))
    await db_session.commit()
    content = flow(task_templates=[
        {"task_template_code": "BRIEF", "required": True, "due_offset_minutes": 120, "assignee_selector": {"user_id": str(TEST_USER_ID)}},
        {"task_template_code": "BRIEF", "title": "Optional extras", "required": False},
    ])
    content["transitions"] = [transition("accept", "intake", "build"), transition("finish", "build", "done")]
    await publish(async_client, "briefed", content)
    subject = await create_task(async_client)
    instance = await start(async_client, "briefed", subject)

    tasks = (await ok(await async_client.get(f"{BASE}/tasks", params={"subject_id": subject["id"]})))["data"]
    brief = next(t for t in tasks if t["title"] == "Write the brief")
    extras = next(t for t in tasks if t["title"] == "Optional extras")
    assert (brief["source"], brief["status"], brief["priority"]) == ("workflow", "assigned", "p2")
    assert (brief["assignee"]["id"], brief["owning_unit"]["id"], brief["created_by"]) == (str(TEST_USER_ID), subject["owning_unit"]["id"], None)
    assert brief["due_at"] is not None and brief["workflow"]["instance_id"] == instance["id"]
    assert [i["text"] for i in brief["checklist"]] == ["Agree scope"]
    assert (extras["status"], extras["assignee"]) == ("open", None)

    [accept] = (await ok(await async_client.get(f"{BASE}/workflow/instances/{instance['id']}/transitions")))["data"]
    assert accept["blocked_reasons"] == ["1 required task(s) of 'Intake' are still open"]

    # The assignee finishes the brief: start, tick the checklist, submit (no review needed).
    brief = await ok(await async_client.post(f"{BASE}/tasks/{brief['id']}/start", headers=if_match(brief)))
    await ok(await async_client.patch(f"{BASE}/tasks/{brief['id']}/checklist/{brief['checklist'][0]['id']}", json={"done": True}))
    brief = await ok(await async_client.post(f"{BASE}/tasks/{brief['id']}/submit", json={}, headers=if_match(brief)))
    assert brief["status"] == "done"

    [accept] = (await ok(await async_client.get(f"{BASE}/workflow/instances/{instance['id']}/transitions")))["data"]
    assert accept["allowed"] is True


async def test_an_approval_step_waits_for_a_decision(async_client):
    content = {"stages": [STAGES[0], STAGES[2]], "transitions": [transition("sign-off", "intake", "done", approval_policy_code="manager")]}
    await publish(async_client, "approved", content)
    instance = await start(async_client, "approved", await create_task(async_client))
    path = f"{BASE}/workflow/instances/{instance['id']}"

    asked = await ok(await async_client.post(f"{path}/transitions", json={"transition_code": "sign-off"}, headers=if_match(instance)))
    assert (asked["outcome"], asked["instance"]["status"]) == ("approval_pending", "waiting_approval")
    assert asked["approval_request_id"] is not None
    instance = asked["instance"]

    instance = await ok(await async_client.post(f"{path}/reject", json={"reason": "Numbers missing"}, headers=if_match(instance)))
    assert (instance["status"], [s["stage_code"] for s in instance["current_stages"]]) == ("running", ["intake"])
    nothing_waits = await async_client.post(f"{path}/approve", json={}, headers=if_match(instance))
    assert nothing_waits.status_code == 409

    asked = await ok(await async_client.post(f"{path}/transitions", json={"transition_code": "sign-off"}, headers=if_match(instance)))
    instance = await ok(await async_client.post(f"{path}/approve", json={"note": "Looks right"}, headers=if_match(asked["instance"])))
    assert (instance["status"], instance["current_stages"]) == ("completed", [])

    history = (await ok(await async_client.get(f"{path}/history")))["data"]
    assert [(h["type"], h["details"].get("decision")) for h in history] == [
        ("started", None),
        ("approval_requested", None),
        ("approval_decided", "rejected"),
        ("approval_requested", None),
        ("approval_decided", "approved"),
        ("transition", None),
        ("completed", None),
    ]


async def test_projects_no_longer_run_workflows(async_client):
    refused = await async_client.post(f"{BASE}/workflow/definitions", json={"code": "launch", "name": "Launch", "subject_type": "work.work_unit"})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "PROJECT_WORKFLOWS_REMOVED")

    await publish(async_client, "task-flow", {"stages": [STAGES[0], STAGES[2]], "transitions": [transition("finish", "intake", "done")]})
    project = await create_project(async_client)
    body = {"definition_code": "task-flow", "subject": {"type": "work.work_unit", "id": project["id"]}}
    refused = await async_client.post(f"{BASE}/workflow/instances", json=body)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "PROJECT_WORKFLOWS_REMOVED")
    assert "workflow_instance_id" not in project


async def test_a_template_and_a_new_project_take_no_workflow(async_client, db_session: AsyncSession):
    db_session.add(WorkTemplate(organization_id=TEST_ORG_ID, work_unit_type_id=BUILTIN_WORK_UNIT_TYPE_IDS["internal"], code="PLAIN", name="Plain"))
    await db_session.commit()
    refused = await async_client.post(f"{BASE}/templates/PLAIN/versions", json={"workflow_definition_code": "anything"})
    assert refused.status_code == 422
    version = await ok(await async_client.post(f"{BASE}/templates/PLAIN/versions", json={"structure": ONE_MILESTONE}), 201)
    assert "workflow_definition_code" not in version
    await ok(await async_client.post(f"{BASE}/templates/PLAIN/versions/1/publish", headers={"If-Match": '"1"'}))
    [listed] = [t for t in (await ok(await async_client.get(f"{BASE}/templates")))["data"] if t["code"] == "PLAIN"]
    assert listed["published_version_no"] == 1 and "published_workflow_definition_code" not in listed

    refused = await async_client.post(
        f"{BASE}/work-units",
        json={"template_code": "PLAIN", "start_workflow": True, "name": "X", "owning_unit_id": str(uuid.uuid4()),
              "manager_user_id": str(TEST_USER_ID), "planned_start": "2026-01-01", "planned_end": "2026-02-01"},
    )
    assert refused.status_code == 422


async def test_workflow_definitions_stop_scoping_by_vertical(async_client, db_session: AsyncSession, caplog):
    vertical_a, vertical_b = uuid.uuid4(), uuid.uuid4()
    db_session.add(
        WorkflowDefinition(
            organization_id=TEST_ORG_ID,
            vertical_id=vertical_a,
            code="legacy-flow",
            name="Legacy Flow",
            subject_type="task.task",
            status="active",
        )
    )
    await db_session.commit()

    with caplog.at_level(logging.WARNING, logger="services.workflows"):
        created = await ok(
            await async_client.post(
                f"{BASE}/workflow/definitions",
                json={"code": "unscoped-flow", "name": "Unscoped Flow", "subject_type": "task.task", "vertical_id": str(vertical_a)},
            ),
            201,
        )
        listed = await ok(await async_client.get(f"{BASE}/workflow/definitions", params={"vertical_id": str(vertical_b)}))

    assert created["vertical"] is None
    by_code = {item["code"]: item for item in listed["data"]}
    assert set(by_code) >= {"legacy-flow", "unscoped-flow"}
    assert by_code["legacy-flow"]["vertical"]["id"] == str(vertical_a)
    assert by_code["unscoped-flow"]["vertical"] is None
    assert sum("Ignoring deprecated vertical_id" in rec.message for rec in caplog.records) >= 2
