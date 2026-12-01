"""
Ready-made task workflows (services/workflow_templates.py): each installs as the company's own
published task workflow, ready for a task type to follow as it is.
"""
import pytest

from tests.conftest import TEST_USER_ID
from tests.test_own_records import error_code
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

TEMPLATES = f"{BASE}/workflow/templates"


async def test_every_template_installs_ready_for_task_types(async_client):
    listed = await ok(await async_client.get(TEMPLATES))
    codes = [t["code"] for t in listed if not t["required_refs"]]
    assert codes[:6] == ["bug-fix", "feature", "creative-deliverable", "service-ticket", "field-work-order", "do-and-review"]
    software = await ok(await async_client.get(TEMPLATES, params={"discipline": "software"}))
    assert [t["code"] for t in software][:2] == ["bug-fix", "feature"]

    for index, code in enumerate(codes):
        installed = await ok(await async_client.post(f"{TEMPLATES}/{code}/install", json={}), 201)
        assert (installed["code"], installed["subject_type"], installed["current_version_no"]) == (code, "task.task", 1)
        task_type = await ok(await async_client.post(f"{BASE}/task-types", json={"code": f"kind_{index}", "name": f"Kind {index}"}), 201)
        linked = await ok(await async_client.put(f"{BASE}/task-types/{task_type['id']}/workflow", json={"definition_code": code}))
        assert linked["workflow"]["code"] == code


async def test_a_task_walks_an_installed_template_through_to_done(async_client):
    await ok(await async_client.post(f"{TEMPLATES}/bug-fix/install", json={}), 201)
    defect = await ok(await async_client.post(f"{BASE}/task-types", json={"code": "defect", "name": "Defect"}), 201)
    await ok(await async_client.put(f"{BASE}/task-types/{defect['id']}/workflow", json={"definition_code": "bug-fix"}))

    task = await create_task(async_client, task_type_code="defect", assignee_user_id=str(TEST_USER_ID), reviewer_user_id=str(TEST_USER_ID))
    for code, status in (("start_fix", "in_progress"), ("ready", "in_review"), ("still_broken", "in_progress"),
                         ("ready", "in_review"), ("verified", "done")):
        response = await async_client.post(f"{BASE}/tasks/{task['id']}/transitions", json={"transition_code": code}, headers=if_match(task))
        task = await ok(response)
        assert task["status"] == status, code
    assert task["review_round"] == 1


async def test_a_code_is_installed_once_and_unknown_templates_are_not_found(async_client):
    await ok(await async_client.post(f"{TEMPLATES}/do-and-review/install", json={}), 201)
    again = await async_client.post(f"{TEMPLATES}/do-and-review/install", json={})
    assert (again.status_code, error_code(again)) == (409, "DUPLICATE_CODE")
    renamed = await ok(await async_client.post(
        f"{TEMPLATES}/do-and-review/install", json={"code": "marketing-review", "name": "Marketing review"},
    ), 201)
    assert (renamed["code"], renamed["name"]) == ("marketing-review", "Marketing review")
    missing = await async_client.post(f"{TEMPLATES}/no-such-thing/install", json={})
    assert (missing.status_code, error_code(missing)) == (404, "WORKFLOW_TEMPLATE_NOT_FOUND")


async def test_a_workflow_is_read_back_and_changed_in_a_new_version(async_client):
    """What a builder does: read the current version, change it, publish it as the next one."""
    import uuid

    await ok(await async_client.post(f"{TEMPLATES}/bug-fix/install", json={}), 201)
    defect = await ok(await async_client.post(f"{BASE}/task-types", json={"code": "defect", "name": "Defect"}), 201)
    await ok(await async_client.put(f"{BASE}/task-types/{defect['id']}/workflow", json={"definition_code": "bug-fix"}))
    before = await create_task(async_client, task_type_code="defect", assignee_user_id=str(TEST_USER_ID))

    versions = await ok(await async_client.get(f"{BASE}/workflow/definitions/bug-fix/versions"))
    assert [(v["version_no"], v["status"], v["current"]) for v in versions] == [(1, "published", True)]
    current = await ok(await async_client.get(f"{BASE}/workflow/definitions/bug-fix/versions/1"))
    content = current["content"]
    assert [s["status_category"] for s in content["stages"]] == ["open", "in_progress", "in_review", "done", "cancelled"]

    # Fixing now belongs to the developers' team, under a new name.
    dev_team = str(uuid.uuid4())
    for stage in content["stages"]:
        if stage["code"] == "fixing":
            stage.update(name="Developing", owner_unit_selector={"unit_id": dev_team})
    await ok(await async_client.post(f"{BASE}/workflow/definitions/bug-fix/versions", json=content), 201)
    await ok(await async_client.post(f"{BASE}/workflow/definitions/bug-fix/versions/2/publish", headers={"If-Match": '"1"'}))
    versions = await ok(await async_client.get(f"{BASE}/workflow/definitions/bug-fix/versions"))
    assert [(v["version_no"], v["current"]) for v in versions] == [(2, True), (1, False)]

    # A task already following it stays on version 1; a new one starts on version 2.
    moved_before = await ok(await async_client.post(
        f"{BASE}/tasks/{before['id']}/transitions", json={"transition_code": "start_fix"}, headers=if_match(before),
    ))
    assert moved_before["governing_workflow"]["stage"]["name"] == "Fixing"
    after = await create_task(async_client, task_type_code="defect", assignee_user_id=str(TEST_USER_ID))
    moved_after = await ok(await async_client.post(
        f"{BASE}/tasks/{after['id']}/transitions", json={"transition_code": "start_fix"}, headers=if_match(after),
    ))
    assert (moved_after["governing_workflow"]["stage"]["name"], moved_after["owning_unit"]["id"]) == ("Developing", dev_team)


# --- Templates whose stages belong to other teams (B3) --------------------------------------

import uuid  # noqa: E402

import services.workflow_templates as workflow_templates  # noqa: E402
from tests.conftest import FakePeopleDirectory  # noqa: E402

CROSS_TEAM = workflow_templates.Template(
    code="seo-fix", name="SEO fix", discipline="digital_marketing", summary="SEO plans it, Development builds it.",
    stages=(
        ("found", "Found", "start", "open"),
        ("build", "Development builds", "normal", "in_progress"),
        ("check", "SEO checks", "normal", "in_review"),
        ("done", "Done", "end", "done"),
    ),
    steps=(("go", "Go", "found", "build"), ("built", "Built", "build", "check"), ("ok", "OK", "check", "done")),
    team_refs={"build": "DEV_TEAM"},
)


@pytest.fixture
def cross_team(monkeypatch):
    monkeypatch.setattr(workflow_templates, "TEMPLATES", (*workflow_templates.TEMPLATES, CROSS_TEAM))
    monkeypatch.setitem(workflow_templates._BY_CODE, CROSS_TEAM.code, CROSS_TEAM)


async def test_a_template_lists_the_teams_it_needs(async_client, cross_team):
    listed = {t["code"]: t for t in await ok(await async_client.get(TEMPLATES))}
    seo_fix = listed["seo-fix"]
    assert seo_fix["required_refs"] == ["DEV_TEAM"]
    assert {s["code"]: s["team_ref"] for s in seo_fix["stages"]} == {"found": None, "build": "DEV_TEAM", "check": None, "done": None}
    assert listed["bug-fix"]["required_refs"] == []


async def test_installing_without_the_team_creates_nothing(async_client, cross_team):
    refused = await async_client.post(f"{TEMPLATES}/seo-fix/install", json={})
    assert (refused.status_code, error_code(refused)) == (422, "TEMPLATE_TEAMS_MISSING")
    assert refused.json()["detail"]["meta"]["missing_refs"] == ["DEV_TEAM"]
    assert (await async_client.get(f"{BASE}/workflow/definitions/seo-fix")).status_code == 404


async def test_a_unit_of_another_company_or_an_inactive_one_is_refused(async_client, cross_team, people: FakePeopleDirectory):
    unknown = await async_client.post(f"{TEMPLATES}/seo-fix/install", json={"team_map": {"DEV_TEAM": str(uuid.uuid4())}})
    assert (unknown.status_code, error_code(unknown)) == (422, "TEMPLATE_TEAM_INVALID")
    closed = people.add_unit("Old dev team", status="inactive")
    inactive = await async_client.post(f"{TEMPLATES}/seo-fix/install", json={"team_map": {"DEV_TEAM": str(closed)}})
    assert error_code(inactive) == "TEMPLATE_TEAM_INVALID"
    people.units_unavailable = True
    down = await async_client.post(f"{TEMPLATES}/seo-fix/install", json={"team_map": {"DEV_TEAM": str(closed)}})
    assert (down.status_code, error_code(down)) == (503, "ORG_UNITS_UNAVAILABLE")
    assert (await async_client.get(f"{BASE}/workflow/definitions/seo-fix")).status_code == 404


async def test_installed_stages_belong_to_the_mapped_team(async_client, cross_team, people: FakePeopleDirectory):
    dev = people.add_unit("Development")
    installed = await ok(
        await async_client.post(f"{TEMPLATES}/seo-fix/install", json={"team_map": {"DEV_TEAM": str(dev), "UNUSED": str(uuid.uuid4())}}),
        201,
    )
    assert installed["current_version_no"] == 1
    version = await ok(await async_client.get(f"{BASE}/workflow/definitions/seo-fix/versions/1"))
    owners = {s["code"]: s["owner_unit_selector"] for s in version["content"]["stages"]}
    assert owners == {"found": {}, "build": {"unit_id": str(dev)}, "check": {}, "done": {}}


# --- Every template, by the workflow rules (B4) -----------------------------------------------

import re  # noqa: E402

WORKFLOW_CODE = re.compile(r"^[a-z0-9\-]+$")
STAGE_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
CATEGORIES = {"open", "in_progress", "in_review", "done", "cancelled"}


@pytest.mark.parametrize("template", workflow_templates.TEMPLATES, ids=lambda t: t.code)
def test_every_template_keeps_the_workflow_rules(template):
    stage_codes = [code for code, *_ in template.stages]
    assert WORKFLOW_CODE.match(template.code)
    assert len(set(stage_codes)) == len(stage_codes), "stage codes repeat"
    assert all(STAGE_CODE.match(code) for code in stage_codes)
    assert len({code for code, *_ in template.steps}) == len(template.steps), "step codes repeat"
    kinds = {code: kind for code, _, kind, _ in template.stages}
    categories = {code: category for code, _, _, category in template.stages}
    assert [code for code, kind in kinds.items() if kind == "start"] == [stage_codes[0]], "one start stage, first"
    ends = {code for code, kind in kinds.items() if kind == "end"}
    assert ends, "an end stage"
    assert all(categories[code] in {"done", "cancelled"} for code in ends)
    assert all(category in CATEGORIES for category in categories.values())

    following: dict[str, set[str]] = {code: set() for code in stage_codes}
    for _, _, source, target in template.steps:
        assert source in following and target in following, f"step {source}->{target} names a missing stage"
        following[source].add(target)
    reached, todo = set(), [stage_codes[0]]
    while todo:
        code = todo.pop()
        if code not in reached:
            reached.add(code)
            todo.extend(following[code])
    assert reached == set(stage_codes), f"unreachable: {set(stage_codes) - reached}"
    for code in stage_codes:
        seen, todo = set(), [code]
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(following[current])
        assert seen & ends, f"{code} can't reach an end"
    assert set(template.team_refs) <= set(stage_codes), "a team named for a missing stage"
    # A template that sends any stage to another team names the team of every stage, so the
    # work comes back (a stage without a team leaves the task where it is).
    if template.team_refs:
        assert set(template.team_refs) == set(stage_codes)
    template.content({ref: uuid.uuid4() for ref in template.required_refs})  # StageDef/TransitionDef accept it


async def test_every_template_installs_with_its_teams(async_client, people: FakePeopleDirectory):
    for template in workflow_templates.TEMPLATES:
        team_map = {ref: str(people.add_unit(ref)) for ref in template.required_refs}
        installed = await ok(await async_client.post(f"{TEMPLATES}/{template.code}/install", json={"team_map": team_map}), 201)
        assert (installed["code"], installed["current_version_no"]) == (template.code, 1), template.code
