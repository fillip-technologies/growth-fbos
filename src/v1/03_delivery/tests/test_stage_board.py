"""
B5: the board by workflow stage. One column per stage, in order (two in-progress stages are two
columns), true counts, each task once, the same view rules as the list, one column paged on its
own, and what each card needs to be moved.
"""
import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import link, publish, step
from tests.test_team_visibility import turn_on_team_visibility
from tests.test_smoke import BASE, create_task, ok

pytestmark = pytest.mark.asyncio

SOCIAL, OTHER = uuid.uuid4(), uuid.uuid4()
WRITER = uuid.uuid4()
STAGES = [
    {"code": "brief", "name": "Brief", "seq": 1, "stage_type": "start", "status_category": "open"},
    {"code": "writing", "name": "Content writing", "seq": 2, "stage_type": "normal", "status_category": "in_progress"},
    {"code": "design", "name": "Graphic design", "seq": 3, "stage_type": "normal", "status_category": "in_progress"},
    {"code": "review", "name": "Review", "seq": 4, "stage_type": "normal", "status_category": "in_review"},
    {"code": "done", "name": "Done", "seq": 5, "stage_type": "end", "status_category": "done"},
]
TRANSITIONS = [
    {"code": "write", "name": "Write", "from": "brief", "to": "writing", "trigger_type": "manual"},
    {"code": "to_design", "name": "To design", "from": "writing", "to": "design", "trigger_type": "manual"},
    {"code": "to_review", "name": "To review", "from": "design", "to": "review", "trigger_type": "manual"},
    {"code": "approve", "name": "Approve", "from": "review", "to": "done", "trigger_type": "manual"},
]


async def board(client, expect: int = 200, **params):
    response = await client.get(f"{BASE}/tasks/board", params={"group_by": "stage", **params})
    return await ok(response, expect) if expect < 400 else response


async def setup(act_as) -> dict[str, list[dict]]:
    """Posts spread over the stages: 2 in brief, 3 in writing, 1 in design, 1 done; one of another team."""
    admin = act_as(ADMIN)
    await publish(admin, "post-flow", stages=STAGES, transitions=TRANSITIONS)
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "post", "name": "Post"}), 201)
    await link(admin, kind, "post-flow")
    made: dict[str, list[dict]] = {"brief": [], "writing": [], "design": [], "done": []}

    async def post(team=SOCIAL, assignee=WRITER) -> dict:
        return await create_task(admin, task_type_code="post", owning_unit_id=str(team), assignee_user_id=str(assignee))

    for _ in range(2):
        made["brief"].append(await post())
    for _ in range(3):
        made["writing"].append(await step(admin, await post(), "write"))
    task = await step(admin, await post(), "write")
    made["design"].append(await step(admin, task, "to_design"))
    task = await step(admin, await step(admin, await step(admin, await post(), "write"), "to_design"), "to_review")
    made["done"].append(await step(admin, task, "approve"))
    made["other"] = [await post(team=OTHER)]
    return made


async def test_each_stage_is_a_column_in_order_with_its_true_count(act_as):
    made = await setup(act_as)
    found = await board(act_as(ADMIN), workflow="post-flow")
    assert found["group_by"] == "stage" and found["workflow"] == "post-flow"
    columns = {c["key"]: c for c in found["columns"]}
    assert [c["key"] for c in found["columns"]] == ["brief", "writing", "design", "review", "done"]
    assert {key: c["count"] for key, c in columns.items()} == {"brief": 3, "writing": 3, "design": 1, "review": 0, "done": 1}
    assert (columns["writing"]["status_category"], columns["design"]["status_category"]) == ("in_progress", "in_progress")
    assert [s["code"] for s in columns["writing"]["steps"]] == ["to_design"]
    every = [t["id"] for c in found["columns"] for t in c["tasks"]]
    assert len(every) == len(set(every)), "a task in two columns"
    assert {t["id"] for t in columns["writing"]["tasks"]} == {t["id"] for t in made["writing"]}


async def test_one_column_pages_on_its_own(act_as):
    await setup(act_as)
    admin = act_as(ADMIN)
    first = await board(admin, workflow="post-flow", column="writing", per_column=2)
    [writing] = first["columns"]
    assert (writing["count"], len(writing["tasks"]), writing["has_more"], writing["next_cursor"]) == (3, 2, True, "2")
    second = await board(admin, workflow="post-flow", column="writing", per_column=2, cursor=writing["next_cursor"])
    [rest] = second["columns"]
    assert (len(rest["tasks"]), rest["has_more"], rest["next_cursor"]) == (1, False, None)
    assert not {t["id"] for t in rest["tasks"]} & {t["id"] for t in writing["tasks"]}


async def test_counts_never_exceed_what_the_caller_may_see(act_as):
    await setup(act_as)
    admin = act_as(ADMIN)
    await turn_on_team_visibility(admin)
    other_team = act_as(Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Other",
        permissions=frozenset({permissions.TASK_READ}), unit_scopes={permissions.TASK_READ: frozenset({OTHER})},
    ))
    columns = {c["key"]: c["count"] for c in (await board(other_team, workflow="post-flow"))["columns"]}
    assert columns == {"brief": 1, "writing": 0, "design": 0, "review": 0, "done": 0}


async def test_cards_say_whether_the_caller_may_move_them(act_as):
    await setup(act_as)
    writer = act_as(Actor(
        user_id=WRITER, organization_id=TEST_ORG_ID, user_type="employee", name="Writer",
        permissions=frozenset({permissions.TASK_READ}),
    ))
    columns = {c["key"]: c for c in (await board(writer, workflow="post-flow"))["columns"]}
    card = columns["writing"]["tasks"][0]
    assert card["governing_workflow"]["can_move"] is True  # their own work
    assert card["dependencies_open"] == 0
    stranger = act_as(Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Stranger",
        permissions=frozenset({permissions.TASK_READ}),
    ))
    columns = {c["key"]: c for c in (await board(stranger, workflow="post-flow"))["columns"]}
    assert columns["writing"]["tasks"][0]["governing_workflow"]["can_move"] is False


async def test_the_workflow_must_be_named_and_known(act_as):
    admin = act_as(ADMIN)
    assert error_code(await board(admin, 422)) == "VALIDATION_ERROR"
    assert (await board(admin, 404, workflow="nope")).status_code == 404
    await setup(act_as)
    assert error_code(await board(admin, 422, workflow="post-flow", cursor="2")) == "VALIDATION_ERROR"
    assert error_code(await board(admin, 422, workflow="post-flow", column="nope")) == "VALIDATION_ERROR"
    # The other boards are unchanged.
    assert (await ok(await admin.get(f"{BASE}/tasks/board")))["group_by"] == "status"
