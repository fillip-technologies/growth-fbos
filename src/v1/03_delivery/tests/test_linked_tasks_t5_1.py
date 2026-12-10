"""Tests for T5-1: idempotent internal linked tasks, close endpoint, and automatic_tasks settings."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

import permissions
from config import settings
from models.task import Task
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as  # noqa: F401
from tests.test_smoke import BASE, if_match, ok

pytestmark = pytest.mark.asyncio

UPSERT_PATH = f"{BASE}/internal/linked-tasks"
CLOSE_PATH = f"{BASE}/internal/linked-tasks/close"


async def test_linked_tasks_idempotent_upsert_close_and_tenant_isolation(async_client, db_session, people):
    team_id = uuid.uuid4()
    owner = people.add("Owner Priya", team_id)

    link_key = f"revenue.quotation:{uuid.uuid4()}:follow_up"
    subject_id = uuid.uuid4()

    first = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": link_key,
                "event_key": "revenue.quotation.sent",
                "title": "Follow up quotation Q-100",
                "task_type_code": "task",
                "subject": {"type": "revenue.quotation", "id": str(subject_id)},
                "assignee_user_id": str(owner.id),
                "checklist": [{"text": "Call buyer", "mandatory": True}],
            },
        ),
        200,
    )
    assert first["created"] is True
    assert first["skipped"] is False
    assert first["status"] == "assigned"
    assert first["assignee_user_id"] == str(owner.id)

    # Second identical delivery -> returns same task, never creates a second one
    second = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": link_key,
                "event_key": "revenue.quotation.sent",
                "title": "Follow up quotation Q-100",
                "task_type_code": "task",
                "subject": {"type": "revenue.quotation", "id": str(subject_id)},
                "assignee_user_id": str(owner.id),
            },
        ),
        200,
    )
    assert second["created"] is False
    assert second["task_id"] == first["task_id"]

    task_detail = await ok(await async_client.get(f"{BASE}/tasks/{first['task_id']}"))
    assert task_detail["source"] == "automatic"
    assert task_detail["link_key"] == link_key
    assert task_detail["owning_unit"]["id"] == str(team_id)  # Auto-placed via S6-4 home_unit_id
    assert len(task_detail["checklist"]) == 1

    # Other organization with identical link_key creates its own isolated task
    other_org = uuid.uuid4()
    other_res = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={
                "organization_id": str(other_org),
                "link_key": link_key,
                "title": "Other org quotation task",
            },
        ),
        200,
    )
    assert other_res["created"] is True
    assert other_res["task_id"] != first["task_id"]

    # Closing org1 leaves org2 untouched
    closed = await ok(
        await async_client.post(
            CLOSE_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": link_key,
                "outcome": "accepted",
            },
        ),
        200,
    )
    assert closed["closed"] is True
    assert closed["status"] == "done"

    # Re-closing is idempotent
    closed_again = await ok(
        await async_client.post(
            CLOSE_PATH,
            json={"organization_id": str(TEST_ORG_ID), "link_key": link_key, "outcome": "accepted"},
        ),
        200,
    )
    assert closed_again["closed"] is False
    assert closed_again["already_closed"] is True

    other_row = await db_session.get(Task, uuid.UUID(other_res["task_id"]))
    assert other_row is not None and other_row.status == "open"


async def test_automatic_tasks_settings_defaults_toggle_off_and_overrides(async_client, db_session, people):
    team_id = uuid.uuid4()
    head = people.add("Head Maya", team_id)
    rep = people.add("Rep Ravi", team_id)
    people.heads[team_id] = [head.id]

    cur = await ok(await async_client.get(f"{BASE}/settings"))
    assert len(cur["automatic_task_catalog"]) >= 12
    assert cur["automatic_tasks"]["revenue.quotation.sent"]["enabled"] is True
    assert cur["automatic_tasks"]["revenue.quotation.sent"]["due_in_days"] == 3

    # Turn off revenue.quotation.sent and customize revenue.contract.sent
    updated = await ok(
        await async_client.patch(
            f"{BASE}/settings",
            json={
                "automatic_tasks": {
                    "revenue.quotation.sent": {"enabled": False},
                    "revenue.contract.sent": {
                        "enabled": True,
                        "due_in_days": 9,
                        "assignee_rule": {"type": "unit_head", "unit_id": str(team_id)},
                    },
                }
            },
            headers=if_match(cur),
        )
    )
    assert updated["automatic_tasks"]["revenue.quotation.sent"]["enabled"] is False
    assert updated["automatic_tasks"]["revenue.contract.sent"]["due_in_days"] == 9

    # Disabled event -> skipped cleanly, 0 tasks created
    skipped = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": f"revenue.quotation:{uuid.uuid4()}:follow_up",
                "event_key": "revenue.quotation.sent",
                "title": "Should be skipped",
                "assignee_user_id": str(rep.id),
            },
        ),
        200,
    )
    assert skipped["created"] is False
    assert skipped["skipped"] is True
    assert skipped["task_id"] is None

    # Customized event -> overrides due_in_days and assignee_rule
    before = datetime.now(timezone.utc)
    custom = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": f"revenue.contract:{uuid.uuid4()}:sign",
                "event_key": "revenue.contract.sent",
                "title": "Get contract signed",
                "owning_unit_id": str(team_id),
                "assignee_user_id": str(rep.id),
            },
        ),
        200,
    )
    assert custom["created"] is True
    assert custom["assignee_user_id"] == str(head.id)
    task_row = await db_session.get(Task, uuid.UUID(custom["task_id"]))
    assert task_row is not None and task_row.due_at is not None
    due_at = task_row.due_at.replace(tzinfo=timezone.utc) if task_row.due_at.tzinfo is None else task_row.due_at
    assert timedelta(days=8) < (due_at - before) < timedelta(days=10)


async def test_linked_tasks_internal_token_and_settings_permissions(async_client, act_as, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "internal_service_token", "svc-secret")
    body = {"organization_id": str(TEST_ORG_ID), "link_key": "k:1", "title": "Token check"}

    assert (await async_client.post(UPSERT_PATH, json=body)).status_code == 403
    assert (
        await async_client.post(CLOSE_PATH, json={"organization_id": str(TEST_ORG_ID), "link_key": "k:1"})
    ).status_code == 403
    assert (
        await async_client.post(UPSERT_PATH, json=body, headers={"X-FBOS-Internal-Token": "svc-secret"})
    ).status_code == 200

    # User without delivery.template.manage gets 403 on PATCH /settings
    no_manage = act_as(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Reader",
            is_superuser=False,
            permissions=frozenset({permissions.TASK_READ}),
        )
    )
    cur = await no_manage.patch(
        f"{BASE}/settings",
        json={"automatic_tasks": {"revenue.quotation.sent": {"enabled": False}}},
        headers={"If-Match": '"0"'},
    )
    assert cur.status_code == 403
