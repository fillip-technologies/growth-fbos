"""
A project template version's structure (version 2): milestones → stages → tasks, checked as it is
saved (schemas/template_structure.py), and published only with at least one milestone.
"""
import copy
import uuid

import pytest

from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio

PERSON = str(uuid.uuid4())

PLAN = {
    "milestones": [
        {
            "key": "discovery", "name": "Discovery", "start_offset_days": 0, "duration_days": 10, "weight": 20,
            "stages": [
                {"key": "d-todo", "name": "To do", "wip_limit": 5, "tasks": [
                    {"key": "brief", "title": "Write the brief", "priority": "p2", "duration_days": 3, "estimate_minutes": 240,
                     "checklist": [{"text": "Agree scope"}], "default_assignee": {"kind": "team_head"}},
                    {"key": "research", "title": "User research", "start_offset_days": 3, "duration_days": 5,
                     "default_assignee": {"kind": "person", "user_id": PERSON}, "depends_on": ["brief"]},
                ]},
                {"key": "d-done", "name": "Done"},
            ],
        },
        {
            "key": "build", "name": "Build", "start_offset_days": 10, "duration_days": 30, "is_billing": True,
            "stages": [{"key": "b-todo", "name": "To do", "tasks": [
                {"key": "pages", "title": "Build the pages", "task_type_code": "task", "depends_on": ["research"]},
            ]}],
        },
    ]
}


async def new_template(client, code: str, kind: str = "internal") -> None:
    body = {"code": code, "name": code.title(), "work_unit_type_code": kind, "owning_unit_id": str(uuid.uuid4())}
    await ok(await client.post(f"{BASE}/templates", json=body), 201)


async def save(client, code: str, structure: dict):
    return await client.post(f"{BASE}/templates/{code}/versions", json={"structure": structure})


async def test_a_plan_is_saved_with_its_defaults_and_read_back(async_client):
    await new_template(async_client, "SITE")
    version = await ok(await save(async_client, "SITE", PLAN), 201)
    structure = version["structure"]
    assert structure["schema_version"] == 2
    discovery, build = structure["milestones"]
    brief, research = discovery["stages"][0]["tasks"]
    assert (brief["task_type_code"], brief["start_offset_days"], brief["default_assignee"]) == ("task", 0, {"kind": "team_head"})
    assert research["default_assignee"] == {"kind": "person", "user_id": PERSON}
    assert (discovery["weight"], discovery["stages"][1]["tasks"]) == (20, [])
    [pages] = build["stages"][0]["tasks"]
    assert (pages["priority"], pages["duration_days"], pages["default_assignee"]) == ("p3", 1, {"kind": "none"})

    await ok(await async_client.post(f"{BASE}/templates/SITE/versions/1/publish", headers={"If-Match": '"1"'}))
    [read] = (await ok(await async_client.get(f"{BASE}/templates/SITE/versions")))["data"]
    assert read["structure"] == structure


@pytest.mark.parametrize(
    "change, expected",
    [
        (lambda p: p["milestones"][1].update(key="discovery"), "unique"),
        (lambda p: p["milestones"][1]["stages"][0]["tasks"][0].update(depends_on=["nothing"]), "doesn't have"),
        (lambda p: p["milestones"][0]["stages"][0]["tasks"][0].update(depends_on=["pages"]), "circle"),
        (lambda p: p["milestones"][0]["stages"][0]["tasks"][0].update(depends_on=["brief"]), "itself"),
        (lambda p: p["milestones"][0].update(stages=[]), "at least 1"),
        (lambda p: p.update(phases=[]), "Extra inputs"),
        (lambda p: p["milestones"][0]["stages"][0]["tasks"][0].update(default_assignee={"kind": "person"}), "user_id"),
        (lambda p: p["milestones"][0].update(duration_days=0), "greater than or equal to 1"),
        (lambda p: p["milestones"][0]["stages"][0]["tasks"][0].update(key="Not A Key"), "pattern"),
    ],
)
async def test_a_structure_that_projects_cant_use_is_refused_as_it_is_saved(async_client, change, expected):
    await new_template(async_client, "BAD")
    plan = copy.deepcopy(PLAN)
    change(plan)
    refused = await save(async_client, "BAD", plan)
    assert refused.status_code == 422
    assert expected in refused.text


async def test_tasks_must_be_of_a_type_the_company_has(async_client):
    await new_template(async_client, "TYPED")
    plan = copy.deepcopy(PLAN)
    plan["milestones"][1]["stages"][0]["tasks"][0]["task_type_code"] = "no-such-type"
    refused = await save(async_client, "TYPED", plan)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "TEMPLATE_INVALID")
    assert "no-such-type" in refused.json()["detail"]["message"]


async def test_an_empty_template_is_kept_as_a_draft_but_not_published(async_client):
    await new_template(async_client, "EMPTY")
    draft = await ok(await save(async_client, "EMPTY", {}), 201)
    assert draft["structure"] == {"schema_version": 2, "milestones": []}
    refused = await async_client.post(f"{BASE}/templates/EMPTY/versions/1/publish", headers={"If-Match": '"1"'})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "TEMPLATE_INVALID")


async def test_a_new_project_from_a_plan_copies_nothing_until_it_is_installed(async_client):
    await new_template(async_client, "LATER")
    await ok(await save(async_client, "LATER", PLAN), 201)
    await ok(await async_client.post(f"{BASE}/templates/LATER/versions/1/publish", headers={"If-Match": '"1"'}))
    project = await create_project(async_client, work_unit_type_code=None, template_code="LATER")
    assert (await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/milestones")))["data"] == []


async def test_ongoing_block_saved_on_retainer_template_and_refused_on_fixed_template(async_client):
    await new_template(async_client, "SMM", kind="retainer")
    retainer_plan = {
        "milestones": [
            {
                "key": "monthly",
                "name": "Monthly social media",
                "ongoing": True,
                "weight": 50,
                "is_billing": True,
                "requires_client_acceptance": True,
                "stages": [
                    {
                        "key": "todo",
                        "name": "To do",
                        "tasks": [
                            {
                                "key": "post",
                                "title": "Publish posts",
                                "repeat": {"rrule": "FREQ=WEEKLY;BYDAY=MO"},
                            }
                        ],
                    }
                ],
            }
        ]
    }
    saved = await ok(await save(async_client, "SMM", retainer_plan), 201)
    [stream] = saved["structure"]["milestones"]
    assert stream["ongoing"] is True
    assert stream["start_offset_days"] is None
    assert stream["duration_days"] is None
    assert stream["weight"] == 0
    assert stream["is_billing"] is False
    assert stream["requires_client_acceptance"] is False

    # Fixed template cannot hold ongoing blocks.
    await new_template(async_client, "FIXED", kind="project")
    refused = await save(async_client, "FIXED", retainer_plan)
    assert refused.status_code == 422
    assert refused.json()["detail"]["details"][0]["field"] == "milestones.monthly.ongoing"


async def test_ongoing_block_validations_on_schedule_and_repeat_until(async_client):
    await new_template(async_client, "RET", kind="retainer")

    missing_duration = copy.deepcopy(PLAN)
    missing_duration["milestones"][0]["duration_days"] = None
    res_missing = await save(async_client, "RET", missing_duration)
    assert res_missing.status_code == 422

    bad_until = {
        "milestones": [
            {
                "key": "monthly",
                "name": "Monthly",
                "ongoing": True,
                "stages": [
                    {
                        "key": "todo",
                        "name": "To do",
                        "tasks": [
                            {
                                "key": "post",
                                "title": "Post",
                                "repeat": {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1", "until": "milestone_end"},
                            }
                        ],
                    }
                ],
            }
        ]
    }
    res_until = await save(async_client, "RET", bad_until)
    assert res_until.status_code == 422
    assert "milestone_end" in res_until.text


async def test_post_ongoing_milestone_only_allowed_on_retainer_project(async_client):
    import uuid
    from tests.test_smoke import BASE, create_project

    retainer = await create_project(async_client, work_unit_type_code="retainer", client_id=str(uuid.uuid4()))
    created = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/milestones",
            json={
                "code": "STREAM",
                "name": "Monthly social media",
                "ongoing": True,
                "weight": 20,
                "is_billing_milestone": True,
                "requires_client_acceptance": True,
            },
        ),
        201,
    )
    assert created["ongoing"] is True
    assert created["planned_date"] is None
    assert created["weight"] == 0
    assert created["is_billing_milestone"] is False
    assert created["requires_client_acceptance"] is False

    missing_date = await async_client.post(
        f"{BASE}/work-units/{retainer['id']}/milestones",
        json={"code": "ONBOARD", "name": "Kick-off", "ongoing": False},
    )
    assert missing_date.status_code == 422

    fixed = await create_project(async_client)
    refused = await async_client.post(
        f"{BASE}/work-units/{fixed['id']}/milestones",
        json={"code": "STREAM", "name": "Monthly social media", "ongoing": True},
    )
    assert refused.status_code == 422
    assert refused.json()["detail"]["details"][0]["field"] == "ongoing"

