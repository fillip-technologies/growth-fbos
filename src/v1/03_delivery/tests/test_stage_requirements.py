"""
B6: a workflow stage's own checklist and required documents. Entering the stage makes its items
on the task; moving on waits for its mandatory items and documents (attached during this stage
run, checked with the documents service, never let through when it can't answer); a send-back
makes the items again, open; going back or dropping the task is never held up.
"""
from datetime import datetime, timezone
import uuid

import pytest

from exceptions import DocumentsUnavailableError
from services import documents_client
from services.documents_client import AttachedDocument
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_task_workflows import link, publish, step
from tests.test_smoke import BASE, create_task, ok

pytestmark = pytest.mark.asyncio

STAGES = [
    {"code": "brief", "name": "Brief", "seq": 1, "stage_type": "start", "status_category": "open"},
    {"code": "design", "name": "Design", "seq": 2, "stage_type": "normal", "status_category": "in_progress",
     "checklist": [{"text": "Sized for Instagram"}, {"text": "Alt text written", "mandatory": False}],
     "evidence": [{"label": "Client approval", "document_category_code": "client_approval"}]},
    {"code": "review", "name": "Review", "seq": 3, "stage_type": "normal", "status_category": "in_review"},
    {"code": "done", "name": "Done", "seq": 4, "stage_type": "end", "status_category": "done"},
    {"code": "dropped", "name": "Dropped", "seq": 5, "stage_type": "end", "status_category": "cancelled"},
]
TRANSITIONS = [
    {"code": "start", "name": "Start", "from": "brief", "to": "design", "trigger_type": "manual"},
    {"code": "hand_in", "name": "Hand in", "from": "design", "to": "review", "trigger_type": "manual"},
    {"code": "drop", "name": "Drop", "from": "design", "to": "dropped", "trigger_type": "manual"},
    {"code": "send_back", "name": "Send back", "from": "review", "to": "design", "trigger_type": "manual"},
    {"code": "approve", "name": "Approve", "from": "review", "to": "done", "trigger_type": "manual"},
]


class FakeDocuments:
    """Stands in for the documents service's /internal/subject-documents."""

    def __init__(self) -> None:
        self.attached: list[tuple[uuid.UUID, AttachedDocument]] = []
        self.unavailable = False

    def attach(self, task_id: str, category: str) -> None:
        self.attached.append((uuid.UUID(task_id), AttachedDocument(uuid.uuid4(), category, datetime.now(timezone.utc))))

    async def subject_documents(self, organization_id, subject_type, subject_id, linked_since):
        if self.unavailable:
            raise DocumentsUnavailableError()
        # A task's files are kept as "delivery.task" (documents routes by the first part).
        assert subject_type == "delivery.task", subject_type
        return [d for task_id, d in self.attached if task_id == subject_id and (linked_since is None or d.linked_at >= linked_since)]


@pytest.fixture
def documents():
    fake = FakeDocuments()
    documents_client.configure(fake)
    yield fake
    documents_client.configure(None)


async def in_design(act_as) -> dict:
    admin = act_as(ADMIN)
    await publish(admin, "post-flow", stages=STAGES, transitions=TRANSITIONS)
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "post", "name": "Post"}), 201)
    await link(admin, kind, "post-flow")
    task = await create_task(admin, task_type_code="post", checklist=[{"text": "Brief read"}])
    return await step(admin, task, "start")


def stage_items(task: dict) -> list[dict]:
    return [item for item in task["checklist"] if item["stage_code"] == "design"]


async def tick_all(client, task: dict) -> dict:
    """Ticks every open item shown: the task's own and the stage's."""
    for item in [i for i in task["checklist"] if not i["done"]]:
        await ok(await client.patch(f"{BASE}/tasks/{task['id']}/checklist/{item['id']}", json={"done": True}))
    return await ok(await client.get(f"{BASE}/tasks/{task['id']}"))


async def test_entering_the_stage_makes_its_items_and_moving_on_waits_for_them(act_as, documents):
    task = await in_design(act_as)
    assert [(i["text"], i["mandatory"], i["done"]) for i in stage_items(task)] == [
        ("Sized for Instagram", True, False), ("Alt text written", False, False),
    ]
    assert [i["stage_code"] for i in task["checklist"] if i["text"] == "Brief read"] == [None]

    admin = act_as(ADMIN)
    steps = {s["code"]: s for s in (await ok(await admin.get(f"{BASE}/tasks/{task['id']}/transitions")))["data"]}
    reasons = " | ".join(steps["hand_in"]["blocked_reasons"])
    assert "1 required item(s) of 'Design' still open" in reasons
    assert "Attach to the task while in 'Design': Client approval" in reasons
    assert error_code(await step(admin, task, "hand_in", 409)) == "TRANSITION_CONDITION_FAILED"

    task = await tick_all(admin, task)
    blocked = await step(admin, task, "hand_in", 409)
    assert "Client approval" in blocked.json()["detail"]["message"]
    documents.attach(task["id"], "other_category")
    assert "Client approval" in (await step(admin, task, "hand_in", 409)).json()["detail"]["message"]
    documents.attach(task["id"], "client_approval")
    task = await step(admin, task, "hand_in")
    assert task["governing_workflow"]["stage"]["code"] == "review"
    # The design items belong to the run that is over: no longer shown on the task.
    assert stage_items(task) == []


async def test_a_send_back_reopens_the_stage_for_a_new_round(act_as, documents):
    task = await in_design(act_as)
    admin = act_as(ADMIN)
    task = await tick_all(admin, task)
    documents.attach(task["id"], "client_approval")
    task = await step(admin, task, "hand_in")
    task = await step(admin, task, "send_back")

    assert [i["done"] for i in stage_items(task)] == [False, False]  # new, open
    # Last round's document doesn't count for this round: it must be attached again.
    task = await tick_all(admin, task)
    assert "Client approval" in (await step(admin, task, "hand_in", 409)).json()["detail"]["message"]
    documents.attach(task["id"], "client_approval")
    task = await step(admin, task, "hand_in")
    task = await step(admin, task, "approve")
    assert task["status"] == "done"


async def test_dropping_the_task_is_never_held_up(act_as, documents):
    task = await in_design(act_as)
    task = await step(act_as(ADMIN), task, "drop")
    assert task["status"] == "cancelled"


async def test_when_documents_cannot_be_checked_the_stage_is_not_left(act_as, documents):
    task = await in_design(act_as)
    admin = act_as(ADMIN)
    task = await tick_all(admin, task)
    documents.attach(task["id"], "client_approval")
    documents.unavailable = True
    refused = await step(admin, task, "hand_in", 409)
    assert "can't be checked right now" in refused.json()["detail"]["message"]
    documents_client.configure(None)  # not set up at all: the same
    assert "can't be checked right now" in (await step(admin, task, "hand_in", 409)).json()["detail"]["message"]


async def test_the_stage_requirements_round_trip_in_the_version(act_as):
    admin = act_as(ADMIN)
    await publish(admin, "post-flow", stages=STAGES, transitions=TRANSITIONS)
    version = await ok(await admin.get(f"{BASE}/workflow/definitions/post-flow/versions/1"))
    design = next(s for s in version["content"]["stages"] if s["code"] == "design")
    assert design["checklist"] == [{"text": "Sized for Instagram", "mandatory": True}, {"text": "Alt text written", "mandatory": False}]
    assert design["evidence"] == [{"label": "Client approval", "document_category_code": "client_approval", "mandatory": True}]


# --- The documents client ------------------------------------------------------------------

import httpx  # noqa: E402

from services.documents_client import SUBJECT_DOCUMENTS_PATH, DocumentsClient  # noqa: E402
from tests.conftest import TEST_ORG_ID  # noqa: E402


async def test_the_client_asks_documents_for_a_tasks_documents_since_a_moment():
    task_id, doc_id = uuid.uuid4(), uuid.uuid4()
    since = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [
            {"document_id": str(doc_id), "category_code": "client_approval", "linked_at": "2026-11-30T10:05:00+00:00"},
        ]})

    client = DocumentsClient(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://documents"), "secret")
    [found] = await client.subject_documents(TEST_ORG_ID, "delivery.task", task_id, since)
    assert (found.document_id, found.category_code) == (doc_id, "client_approval")
    assert seen[0].url.path == SUBJECT_DOCUMENTS_PATH
    assert seen[0].url.params["linked_since"] == since.isoformat()
    assert seen[0].headers["X-FBOS-Internal-Token"] == "secret"


@pytest.mark.parametrize("answer", [httpx.Response(503, json={}), httpx.Response(200, json={"oops": True})])
async def test_the_client_reports_documents_it_cannot_get(answer):
    client = DocumentsClient(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer), base_url="http://documents"), "")
    with pytest.raises(DocumentsUnavailableError):
        await client.subject_documents(TEST_ORG_ID, "delivery.task", uuid.uuid4(), None)


async def test_a_hand_in_names_the_missing_field_by_its_label(act_as, documents):
    """A required-on-submit field left empty is named as the form names it, not by its key."""
    admin = act_as(ADMIN)
    await publish(admin, "asset-flow", stages=STAGES, transitions=TRANSITIONS)
    fields = [{"key": "asset_url", "label": "Asset link", "type": "url", "required_on_submit": True}]
    kind = await ok(await admin.post(f"{BASE}/task-types", json={"code": "asset", "name": "Asset", "fields": fields}), 201)
    await link(admin, kind, "asset-flow")
    task = await step(admin, await create_task(admin, task_type_code="asset"), "start")

    steps = {s["code"]: s for s in (await ok(await admin.get(f"{BASE}/tasks/{task['id']}/transitions")))["data"]}
    assert "Fill in first: Asset link" in steps["hand_in"]["blocked_reasons"]
    assert "asset_url" not in " ".join(steps["hand_in"]["blocked_reasons"])
