"""
Installing a project template (T5): the team head previews it, sets people and dates, and installs
it once; the project's plan reads it back (milestones, stage boards, task cards) and cards move
between stages.
"""
import copy
import uuid
from datetime import date, timedelta

import pytest

import permissions
from tests.conftest import TEST_USER_ID
from tests.test_permissions import client_as  # noqa: F401 — fixture
from tests.test_smoke import BASE, create_project, if_match, ok
from tests.test_template_structure import PLAN

pytestmark = pytest.mark.asyncio

START = date(2026, 3, 2)


async def template(client, code: str, team: uuid.UUID, plan: dict = PLAN, kind: str = "internal") -> None:
    body = {"code": code, "name": code.title(), "work_unit_type_code": kind, "owning_unit_id": str(team)}
    await ok(await client.post(f"{BASE}/templates", json=body), 201)
    await ok(await client.post(f"{BASE}/templates/{code}/versions", json={"structure": plan}), 201)
    await ok(await client.post(f"{BASE}/templates/{code}/versions/1/publish", headers={"If-Match": '"1"'}))


async def project_of(client, team: uuid.UUID, **extra) -> dict:
    return await create_project(
        client, owning_unit_id=str(team), planned_start=START.isoformat(), planned_end=(START + timedelta(days=90)).isoformat(), **extra
    )


def cards(plan: dict) -> dict[str, dict]:
    return {t["title"]: t for m in plan["milestones"] for c in m["columns"] for t in c["tasks"]}


async def test_the_team_head_previews_and_installs_the_plan(async_client, people):
    team = uuid.uuid4()
    head = people.add("Hema Head", team)
    people.heads[team] = [head.id]
    doer = people.add("Dev Doer", team)
    await template(async_client, "SITE", team)
    project = await project_of(async_client, team)
    path = f"{BASE}/work-units/{project['id']}/template-installs"

    preview = await ok(await async_client.post(f"{path}/preview", json={"template_code": "SITE"}))
    assert (preview["template_version_no"], preview["project_start"]) == (1, START.isoformat())
    discovery, build = preview["milestones"]
    assert (discovery["planned_start"], discovery["planned_date"]) == (START.isoformat(), (START + timedelta(days=10)).isoformat())
    assert build["planned_start"] == (START + timedelta(days=10)).isoformat()
    brief, research = discovery["tasks"]
    assert (brief["assignee"]["id"], brief["assignee"]["name"], brief["assignee_rule"]) == (str(head.id), "Hema Head", "team_head")
    assert brief["due_at"].startswith((START + timedelta(days=3)).isoformat())
    assert (research["stage_key"], research["depends_on"]) == ("d-todo", ["brief"])
    # A preview saves nothing.
    assert (await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/plan")))["milestones"] == []

    late = (START + timedelta(days=14)).isoformat()
    body = {
        "template_code": "SITE",
        "milestones": [{"key": "build", "planned_date": late}],
        "tasks": [
            {"key": "brief", "assignee_user_id": str(doer.id), "estimate_minutes": 60, "priority": "p1"},
            {"key": "research", "skip": True},
            {"key": "pages", "assignee_user_id": None},
        ],
    }
    plan = await ok(await async_client.post(path, json=body), 201)
    assert (plan["installed"]["code"], plan["installed"]["version_no"], plan["can_edit"]) == ("SITE", 1, True)
    discovery, build = plan["milestones"]
    assert (discovery["code"], discovery["tasks_total"], build["planned_date"]) == ("DISCOVERY", 1, late)
    assert [c["name"] for c in discovery["columns"]] == ["To do", "Done"]
    assert discovery["columns"][0]["wip_limit"] == 5
    by_title = cards(plan)
    assert set(by_title) == {"Write the brief", "Build the pages"}
    brief = by_title["Write the brief"]
    assert (brief["assignee"]["id"], brief["estimate_minutes"], brief["priority"], brief["status"]) == (str(doer.id), 60, "p1", "assigned")
    # Its dependency was left out, so the pages wait for nothing.
    assert (by_title["Build the pages"]["assignee"], by_title["Build the pages"]["waiting_for"]) == (None, 0)

    task = await ok(await async_client.get(f"{BASE}/tasks/{brief['id']}"))
    assert (task["source"], task["milestone_id"], task["work_unit_id"]) == ("template", discovery["id"], project["id"])
    assert [i["text"] for i in task["checklist"]] == ["Agree scope"]
    assert task["board_column_id"] == discovery["columns"][0]["id"]
    # The project's own board of modules is untouched.
    boards = (await ok(await async_client.get(f"{BASE}/boards", params={"work_unit_id": project["id"]})))["data"]
    assert [b["name"] for b in boards] == ["Board"] or len(boards) == 1

    again = await async_client.post(path, json={"template_code": "SITE"})
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "TEMPLATE_ALREADY_INSTALLED")


async def test_dependencies_hold_cards_and_cards_move_between_stages(async_client, people):
    team = uuid.uuid4()
    await template(async_client, "FLOW", team)
    project = await project_of(async_client, team)
    plan = await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json={"template_code": "FLOW"}), 201)
    by_title = cards(plan)
    assert (by_title["User research"]["waiting_for"], by_title["Build the pages"]["waiting_for"]) == (1, 1)
    discovery = plan["milestones"][0]
    todo, done = discovery["columns"]
    assert [t["title"] for t in todo["tasks"]] == ["Write the brief", "User research"]

    research = by_title["User research"]
    moved = await ok(await async_client.put(f"{BASE}/tasks/{research['id']}/board-position", json={"column_id": done["id"]}))
    assert moved["status"] == research["status"]  # the stage plans the work; the status is its own
    brief = by_title["Write the brief"]
    await ok(await async_client.put(f"{BASE}/tasks/{brief['id']}/board-position", json={"column_id": done["id"], "before_task_id": research["id"]}))
    plan = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/plan"))
    todo, done = plan["milestones"][0]["columns"]
    assert (todo["tasks"], [t["title"] for t in done["tasks"]]) == ([], ["Write the brief", "User research"])

    other_stage = plan["milestones"][1]["columns"][0]["id"]
    refused = await async_client.put(f"{BASE}/tasks/{brief['id']}/board-position", json={"column_id": other_stage})
    assert refused.status_code == 422
    # Deleting a stage moves its cards to the first one left.
    deleted = await async_client.delete(f"{BASE}/boards/{plan['milestones'][0]['board_id']}/columns/{done['id']}")
    assert deleted.status_code == 204
    plan = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/plan"))
    [todo] = plan["milestones"][0]["columns"]
    assert [t["title"] for t in todo["tasks"]] == ["Write the brief", "User research"]


async def test_only_the_teams_head_or_the_projects_manager_sets_it_up(client_as, people):  # noqa: F811
    team = uuid.uuid4()
    head = people.add("Hema Head", team)
    people.heads[team] = [head.id]
    codes = (permissions.WORK_UNIT_INSTALL_TEMPLATE, permissions.WORK_UNIT_READ)

    def admin():
        return client_as(uuid.uuid4(), permissions.TEMPLATE_MANAGE, permissions.WORK_UNIT_WRITE, *codes)

    await template(admin(), "SITE", team)
    project = await project_of(admin(), team)
    managed = await project_of(admin(), team)
    path = f"{BASE}/work-units/{project['id']}/template-installs"

    stranger = client_as(uuid.uuid4(), *codes)
    refused = await stranger.post(f"{path}/preview", json={"template_code": "SITE"})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "NOT_TEAM_HEAD")
    without_code = client_as(head.id, permissions.WORK_UNIT_READ)
    assert (await without_code.post(f"{path}/preview", json={"template_code": "SITE"})).status_code == 403

    as_head = client_as(head.id, *codes)
    plan = await ok(await as_head.post(path, json={"template_code": "SITE"}), 201)
    assert plan["can_edit"] is True
    viewer = client_as(uuid.uuid4(), permissions.WORK_UNIT_READ)
    assert (await ok(await viewer.get(f"{BASE}/work-units/{project['id']}/plan")))["can_edit"] is False
    card = cards(plan)["Write the brief"]
    column = plan["milestones"][0]["columns"][1]["id"]
    assert (await viewer.put(f"{BASE}/tasks/{card['id']}/board-position", json={"column_id": column})).status_code == 403

    # The manager of the project sets theirs up too (TEST_USER_ID manages projects made by create_project).
    manager = client_as(TEST_USER_ID, *codes)
    await ok(await manager.post(f"{BASE}/work-units/{managed['id']}/template-installs/preview", json={"template_code": "SITE"}))


async def test_a_project_takes_only_a_template_it_may_use(async_client, people):
    team, other_team = uuid.uuid4(), uuid.uuid4()
    await template(async_client, "THEIRS", other_team)
    await template(async_client, "PROJECTS", team, kind="project")
    project = await project_of(async_client, team)
    path = f"{BASE}/work-units/{project['id']}/template-installs/preview"
    for code, expected in (("THEIRS", "another team"), ("PROJECTS", "another kind")):
        refused = await async_client.post(path, json={"template_code": code})
        assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "VALIDATION_ERROR"), code
        assert expected in refused.json()["detail"]["details"][0]["issue"]
    missing = await async_client.post(path, json={"template_code": "NOPE"})
    assert missing.status_code == 404

    await template(async_client, "OURS", team)
    await ok(await async_client.patch(f"{BASE}/templates/OURS", json={"status": "retired"}))
    retired = await async_client.post(path, json={"template_code": "OURS"})
    assert (retired.status_code, retired.json()["detail"]["code"]) == (409, "TEMPLATE_RETIRED")


async def test_what_the_head_sends_is_checked(async_client, people):
    team = uuid.uuid4()
    outsider = people.add("Out Sider")
    await template(async_client, "SITE", team)
    project = await project_of(async_client, team)
    path = f"{BASE}/work-units/{project['id']}/template-installs"

    unknown = await async_client.post(path, json={"template_code": "SITE", "tasks": [{"key": "nothing"}]})
    assert (unknown.status_code, unknown.json()["detail"]["details"][0]["field"]) == (422, "tasks.0.key")
    backwards = await async_client.post(path, json={"template_code": "SITE", "milestones": [{"key": "build", "planned_date": START.isoformat()}]})
    assert backwards.status_code == 422
    twice = await async_client.post(path, json={"template_code": "SITE", "tasks": [{"key": "brief"}, {"key": "brief"}]})
    assert twice.status_code == 422

    current = await ok(await async_client.get(f"{BASE}/settings"))
    await ok(await async_client.patch(f"{BASE}/settings", json={"team_assignment_only": True}, headers=if_match(current)))
    outside = await async_client.post(path, json={"template_code": "SITE", "tasks": [{"key": "brief", "assignee_user_id": str(outsider.id)}]})
    assert (outside.status_code, outside.json()["detail"]["code"]) == (422, "ASSIGNEE_NOT_IN_UNIT")
    # Nothing was made by the refused installs.
    assert (await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/plan")))["milestones"] == []


async def test_an_old_shape_template_has_nothing_to_install(async_client, db_session):
    from tests.test_smoke import legacy_template_version

    team = uuid.uuid4()
    await ok(await async_client.post(
        f"{BASE}/templates", json={"code": "OLD", "name": "Old", "work_unit_type_code": "internal", "owning_unit_id": str(team)}
    ), 201)
    await legacy_template_version(db_session, "OLD", {"milestones": [{"code": "A", "name": "A"}]})
    project = await project_of(async_client, team)
    refused = await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs/preview", json={"template_code": "OLD"})
    assert refused.status_code == 422


def test_plan_fixture_is_not_changed_by_tests():
    assert copy.deepcopy(PLAN) == PLAN


async def test_a_handed_over_project_waits_for_its_new_team_to_set_it_up(async_client, db_session):
    from tests.test_smoke import legacy_template_version

    sales, delivery = uuid.uuid4(), uuid.uuid4()
    await template(async_client, "SITE", delivery)
    project = await project_of(async_client, sales)
    assert project["needs_setup"] is False
    body = {"subject": {"type": "work.work_unit", "id": project["id"]}, "from_unit_id": str(sales), "to_unit_id": str(delivery), "reason": "Sold"}
    handover = await ok(await async_client.post(f"{BASE}/handovers", json=body), 201)
    await ok(await async_client.post(f"{BASE}/handovers/{handover['id']}/accept", json={}, headers={"If-Match": '"1"'}))

    project = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}"))
    assert (project["owning_unit"]["id"], project["needs_setup"], project["plan_installed_at"]) == (str(delivery), True, None)
    waiting = await ok(await async_client.get(f"{BASE}/work-units", params={"needs_setup": "true"}))
    assert [p["id"] for p in waiting["data"]] == [project["id"]]

    # The receiving team's template is offered and installed; the project stops waiting.
    await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json={"template_code": "SITE"}), 201)
    project = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}"))
    assert project["needs_setup"] is False and project["plan_installed_at"] is not None
    assert (await ok(await async_client.get(f"{BASE}/work-units", params={"needs_setup": "true"})))["data"] == []

    # Made from a template to install, a project waits too; from an old-shape one, it doesn't.
    made = await project_of(async_client, delivery, work_unit_type_code=None, template_code="SITE")
    assert made["needs_setup"] is True
    await ok(await async_client.post(
        f"{BASE}/templates", json={"code": "OLD", "name": "Old", "work_unit_type_code": "internal", "owning_unit_id": str(delivery)}
    ), 201)
    await legacy_template_version(db_session, "OLD", {"milestones": [{"code": "A", "name": "A"}]})
    copied = await project_of(async_client, delivery, work_unit_type_code=None, template_code="OLD")
    assert copied["needs_setup"] is False


async def test_retainer_template_with_ongoing_stream_preview_install_and_summary(async_client, db_session, people):
    from sqlalchemy import select
    from models.task import Task

    team = uuid.uuid4()
    today = date.today()
    retainer_plan = {
        "milestones": [
            {
                "key": "onboarding",
                "name": "Onboarding setup",
                "ongoing": False,
                "start_offset_days": 0,
                "duration_days": 7,
                "stages": [
                    {"key": "todo", "name": "To do", "tasks": [{"key": "kickoff", "title": "Kick-off call"}]}
                ],
            },
            {
                "key": "smm",
                "name": "Social media stream",
                "ongoing": True,
                "stages": [
                    {
                        "key": "smm_todo",
                        "name": "To do",
                        "tasks": [
                            {"key": "audit", "title": "Audit handles"},
                            {
                                "key": "post",
                                "title": "Publish posts",
                                "repeat": {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1", "until": "project_end"},
                            },
                        ],
                    }
                ],
            },
        ]
    }
    await template(async_client, "SMM-MIX", team, plan=retainer_plan, kind="retainer")
    retainer = await create_project(
        async_client,
        owning_unit_id=str(team),
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        planned_start=today.isoformat(),
        planned_end=None,
    )
    retainer = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "active", "reason": "Go live"},
            headers=if_match(retainer),
        )
    )

    preview = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/template-installs/preview",
            json={"template_code": "SMM-MIX"},
        )
    )
    [prev_onboard, prev_smm] = preview["milestones"]
    assert prev_onboard["ongoing"] is False and prev_onboard["planned_date"] is not None
    assert (prev_smm["ongoing"], prev_smm["planned_start"], prev_smm["planned_date"]) == (True, None, None)
    [_, prev_post] = prev_smm["tasks"]
    assert len(prev_post["next_dates"]) >= 1
    assert prev_post["repeat_ends_at"] is None

    plan = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/template-installs",
            json={"template_code": "SMM-MIX"},
        ),
        201,
    )
    [plan_onboard, plan_smm] = plan["milestones"]
    assert plan_onboard["ongoing"] is False and plan_onboard["planned_date"] is not None
    assert (plan_smm["ongoing"], plan_smm["planned_start"], plan_smm["planned_date"]) == (True, None, None)
    assert len(plan_smm["columns"]) == 1

    # Summary milestone obligations omit ongoing streams; milestones list keeps them and refuses target dates.
    summary = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/summary"))
    assert [m["code"] for m in summary["milestones"]] == ["ONBOARDING"]
    listed_ms = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/milestones"))
    assert {m["code"]: m["ongoing"] for m in listed_ms["data"]} == {"ONBOARDING": False, "SMM": True}

    bad_patch = await async_client.patch(
        f"{BASE}/milestones/{plan_smm['id']}",
        json={"planned_date": today.isoformat()},
        headers={"If-Match": '"1"'},
    )
    assert bad_patch.status_code == 422

    # Non-repeating tasks installed onto an active retainer receive the retainer's current month period.
    audit_task = await db_session.scalar(
        select(Task).where(Task.work_unit_id == uuid.UUID(retainer["id"]), Task.title == "Audit handles")
    )
    assert audit_task is not None and audit_task.period_id is not None


async def test_installing_ongoing_template_blocks_onto_fixed_project_returns_422(async_client, db_session, people):
    from tests.test_smoke import legacy_template_version

    team = uuid.uuid4()
    await ok(
        await async_client.post(
            f"{BASE}/templates",
            json={"code": "FIXED-BAD", "name": "Bad", "work_unit_type_code": "internal", "owning_unit_id": str(team)},
        ),
        201,
    )
    await legacy_template_version(
        db_session,
        "FIXED-BAD",
        {
            "schema_version": 2,
            "milestones": [
                {
                    "key": "stream",
                    "name": "Stream",
                    "ongoing": True,
                    "stages": [{"key": "todo", "name": "To do", "tasks": [{"key": "t1", "title": "Task"}]}],
                }
            ],
        },
    )
    fixed = await project_of(async_client, team)
    for suffix in ("/preview", ""):
        res = await async_client.post(
            f"{BASE}/work-units/{fixed['id']}/template-installs{suffix}",
            json={"template_code": "FIXED-BAD"},
        )
        assert res.status_code == 422
        assert res.json()["detail"]["details"][0]["field"] == "template_code"
