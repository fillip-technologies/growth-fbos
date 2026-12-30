"""Delivery's side of document attachments: subject access for projects and tasks."""

import uuid

import pytest

from dependencies import get_actor
from main import app
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, create_project, create_task, if_match

pytestmark = pytest.mark.asyncio


def access_url(subject_type: str, subject_id: str, action: str = "read") -> str:
    return f"{BASE}/internal/subject-access/{subject_type}/{subject_id}?action={action}"


async def test_open_project_accepts_documents(async_client):
    project = await create_project(async_client, name="Alpha Project")

    # Both delivery.project and delivery.work_unit alias to the same Universal Work Unit
    for stype in ("delivery.project", "delivery.work_unit", "work.work_unit"):
        res = await async_client.get(access_url(stype, project["id"], "attach"))
        assert res.status_code == 200
        data = res.json()
        assert data["organization_id"] == str(TEST_ORG_ID)
        assert data["label"] == "Alpha Project"
        assert data["type"] == stype
        assert data["id"] == project["id"]


async def test_closed_or_cancelled_project_is_readable_but_locked_for_new_files(async_client):
    project = await create_project(async_client, name="Beta Project")

    # Cancel the project
    cancel_res = await async_client.post(
        f"{BASE}/work-units/{project['id']}/status",
        json={"to_status": "cancelled", "reason": "Scrapped"},
        headers=if_match(project),
    )
    assert cancel_res.status_code == 200

    # Reading files on cancelled project is still allowed
    read_res = await async_client.get(access_url("delivery.project", project["id"], "read"))
    assert read_res.status_code == 200
    assert read_res.json()["label"] == "Beta Project"

    # Attaching files to cancelled project is rejected with 409 SUBJECT_LOCKED
    attach_res = await async_client.get(access_url("delivery.project", project["id"], "attach"))
    assert attach_res.status_code == 409
    assert attach_res.json()["detail"]["code"] == "SUBJECT_LOCKED"


async def test_project_records_of_other_orgs_and_unknown_types_are_404(async_client):
    project = await create_project(async_client)
    other_org = {"X-Organization-Id": str(uuid.uuid4())}

    # Other organization
    res = await async_client.get(access_url("delivery.project", project["id"]), headers=other_org)
    assert res.status_code == 404

    # Unknown subject type
    unknown_type = await async_client.get(access_url("delivery.unknown_entity", project["id"]))
    assert unknown_type.status_code == 404


async def test_subject_access_enforces_permissions(async_client):
    project = await create_project(async_client)

    async def project_reader() -> Actor:
        return Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="member",
            name="Reader",
            permissions=frozenset({"delivery.work_unit.read"}),
        )

    app.dependency_overrides[get_actor] = project_reader
    try:
        # Can read
        assert (await async_client.get(access_url("delivery.project", project["id"], "read"))).status_code == 200
        # Cannot attach without delivery.work_unit.write
        attach = await async_client.get(access_url("delivery.project", project["id"], "attach"))
        assert attach.status_code == 403
        assert attach.json()["detail"]["code"] == "PERMISSION_DENIED"
    finally:
        app.dependency_overrides.pop(get_actor, None)


async def test_task_subject_access(async_client):
    project = await create_project(async_client)
    task = await create_task(
        async_client,
        title="Sample Task",
        subject={"type": "work.work_unit", "id": project["id"]},
    )

    # Read and attach on open task
    assert (await async_client.get(access_url("delivery.task", task["id"], "read"))).status_code == 200
    assert (await async_client.get(access_url("delivery.task", task["id"], "attach"))).status_code == 200


async def test_task_assignee_with_read_only_may_attach_to_open_task(async_client):
    assignee_id = uuid.uuid4()
    open_task = await create_task(async_client, title="Assigned Task", assignee_user_id=str(assignee_id))

    async def assignee_reader() -> Actor:
        return Actor(
            user_id=assignee_id,
            organization_id=TEST_ORG_ID,
            user_type="member",
            name="Assignee",
            permissions=frozenset({"delivery.task.read"}),
            own_records_only=frozenset({"delivery.task.read"}),
        )

    previous = app.dependency_overrides[get_actor]
    app.dependency_overrides[get_actor] = assignee_reader
    try:
        for stype in ("delivery.task", "task.task"):
            res = await async_client.get(access_url(stype, open_task["id"], "attach"))
            assert res.status_code == 200
            data = res.json()
            assert data["id"] == open_task["id"]
            assert data["label"] == "Assigned Task"
    finally:
        app.dependency_overrides[get_actor] = previous


async def test_task_assignee_gets_subject_locked_on_done_or_cancelled_task(async_client):
    cancelled = await create_task(async_client, title="Cancelled Task", assignee_user_id=str(TEST_USER_ID))
    cancel_res = await async_client.post(
        f"{BASE}/tasks/{cancelled['id']}/cancel",
        json={"reason": "No longer needed"},
        headers=if_match(cancelled),
    )
    assert cancel_res.status_code == 200, cancel_res.text

    done = await create_task(async_client, title="Done Task", assignee_user_id=str(TEST_USER_ID))
    started = await async_client.post(f"{BASE}/tasks/{done['id']}/start", headers=if_match(done))
    assert started.status_code == 200, started.text
    submitted = await async_client.post(f"{BASE}/tasks/{done['id']}/submit", json={}, headers=if_match(started.json()))
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "done"

    async def assignee_reader() -> Actor:
        return Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="member",
            name="Assignee",
            permissions=frozenset({"delivery.task.read"}),
            own_records_only=frozenset({"delivery.task.read"}),
        )

    previous = app.dependency_overrides[get_actor]
    app.dependency_overrides[get_actor] = assignee_reader
    try:
        for task in (cancelled, done):
            res = await async_client.get(access_url("delivery.task", task["id"], "attach"))
            assert res.status_code == 409
            assert res.json()["detail"]["code"] == "SUBJECT_LOCKED"
    finally:
        app.dependency_overrides[get_actor] = previous


async def test_non_assignee_with_task_read_only_cannot_attach(async_client):
    assignee_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    task = await create_task(async_client, title="Other Person Task", assignee_user_id=str(assignee_id))

    async def other_reader() -> Actor:
        return Actor(
            user_id=other_user_id,
            organization_id=TEST_ORG_ID,
            user_type="member",
            name="Other Reader",
            permissions=frozenset({"delivery.task.read"}),
        )

    previous = app.dependency_overrides[get_actor]
    app.dependency_overrides[get_actor] = other_reader
    try:
        for stype in ("delivery.task", "task.task"):
            res = await async_client.get(access_url(stype, task["id"], "attach"))
            assert res.status_code == 403
            assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
    finally:
        app.dependency_overrides[get_actor] = previous


async def test_task_assignee_without_task_read_cannot_attach(async_client):
    assignee_id = uuid.uuid4()
    task = await create_task(async_client, title="No Read Task", assignee_user_id=str(assignee_id))

    async def no_permissions_actor() -> Actor:
        return Actor(
            user_id=assignee_id,
            organization_id=TEST_ORG_ID,
            user_type="member",
            name="No Read",
            permissions=frozenset(),
        )

    previous = app.dependency_overrides[get_actor]
    app.dependency_overrides[get_actor] = no_permissions_actor
    try:
        for stype in ("delivery.task", "task.task"):
            res = await async_client.get(access_url(stype, task["id"], "attach"))
            assert res.status_code == 403
            assert res.json()["detail"]["code"] == "PERMISSION_DENIED"
    finally:
        app.dependency_overrides[get_actor] = previous


async def test_internal_effort_sums_minutes_per_person_day_and_billable_flag(async_client):
    task = await create_task(async_client)
    for day, minutes, billable in [("2026-01-05", 60, True), ("2026-01-05", 30, True), ("2026-01-05", 45, False), ("2026-02-10", 20, True)]:
        res = await async_client.post(
            f"{BASE}/tasks/{task['id']}/time-entries", json={"work_date": day, "minutes": minutes, "billable": billable}
        )
        assert res.status_code == 201, res.text

    params = {"organization_id": str(TEST_ORG_ID), "from": "2026-01-01", "to": "2026-01-31"}
    res = await async_client.get(f"{BASE}/internal/effort", params=params)
    assert res.status_code == 200, res.text
    rows = {(r["day"], r["billable"]): r["minutes"] for r in res.json()["data"]}
    assert rows == {("2026-01-05", True): 90, ("2026-01-05", False): 45}

    other = await async_client.get(f"{BASE}/internal/effort", params={**params, "organization_id": str(uuid.uuid4())})
    assert other.json()["data"] == []
    bad = await async_client.get(f"{BASE}/internal/effort", params={**params, "from": "2026-02-01"})
    assert bad.status_code == 422
