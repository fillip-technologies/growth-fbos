"""Tests for RW-1: blueprint rules, custom dates, modes, non-working-day policy, and tasks.recurring_rule_id."""

import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio

MONDAYS_AT_9 = "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0"


async def test_blueprint_rule_create_personal_team_validation_and_patch(async_client, db_session, people):
    doer = people.add("Riya")
    reviewer = people.add("Karan")
    team_id = uuid.uuid4()

    # 1. Personal blueprint rule: no subject, no owning_unit_id -> defaults assignee to creator
    personal_res = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {
                "title": "Weekly plan for {date}",
                "description": "Prepare week goals",
                "task_type_code": "task",
                "priority": "p2",
                "estimate_minutes": 45,
                "checklist": [{"text": "Review backlog", "mandatory": True}],
                "attributes": {"channel": "internal"},
                "labels": ["planning"],
            },
            "rrule": MONDAYS_AT_9,
            "timezone": "Asia/Kolkata",
            "starts_at": "2026-10-01T00:00:00Z",
            "on_non_working_day": "move_previous",
            "mode": "after_done",
        },
    )
    assert personal_res.status_code == 201, personal_res.text
    personal = personal_res.json()
    assert personal["template_code"] is None
    assert personal["owning_unit"] is None
    assert personal["subject"] is None
    assert personal["blueprint"]["title"] == "Weekly plan for {date}"
    assert personal["assignee"]["id"] == str(TEST_USER_ID)
    assert personal["created_by"]["id"] == str(TEST_USER_ID)
    assert personal["on_non_working_day"] == "move_previous"
    assert personal["mode"] == "after_done"

    # 2. Validation: neither template_code nor blueprint -> 422; both -> 422
    neither = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={"rrule": MONDAYS_AT_9, "starts_at": "2026-10-01T00:00:00Z"},
    )
    assert neither.status_code == 422

    both = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "template_code": "ANY",
            "blueprint": {"title": "X", "task_type_code": "task"},
            "owning_unit_id": str(team_id),
            "rrule": MONDAYS_AT_9,
            "starts_at": "2026-10-01T00:00:00Z",
        },
    )
    assert both.status_code == 422

    # 3. Team blueprint rule with assignee_rule and custom rdates only
    team_res = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {
                "title": "SEO Audit – {month_name} {year}",
                "task_type_code": "task",
                "priority": "p1",
                "checklist": [{"text": "Crawl check", "mandatory": True}],
            },
            "owning_unit_id": str(team_id),
            "assignee_user_id": str(doer.id),
            "reviewer_user_id": str(reviewer.id),
            "assignee_rule": {"kind": "unit_head", "unit_id": str(team_id)},
            "rdates": ["2026-10-15T09:00:00Z", "2026-11-15T09:00:00Z"],
            "starts_at": "2026-10-01T00:00:00Z",
            "due_in_days": 3,
        },
    )
    assert team_res.status_code == 201, team_res.text
    team_rule = team_res.json()
    assert team_rule["rrule"] is None
    assert len(team_rule["rdates"]) == 2
    assert team_rule["assignee_rule"] == {"kind": "unit_head", "unit_id": str(team_id)}
    assert team_rule["owning_unit"]["id"] == str(team_id)

    # Patching owning_unit_id=None IS allowed on a blueprint rule (unlike template rules)
    cleared = await async_client.patch(
        f"{BASE}/recurring-task-rules/{team_rule['id']}",
        headers={"If-Match": f'"{team_rule["version"]}"'},
        json={"owning_unit_id": None, "on_non_working_day": "keep"},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["owning_unit"] is None
    assert cleared.json()["on_non_working_day"] == "keep"


async def test_recurring_rules_mine_filter_and_tenant_isolation(act_as, people):
    admin_client = act_as(ADMIN)
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    other_user = people.add("Other")

    await admin_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {"title": "My rule", "task_type_code": "task"},
            "rrule": MONDAYS_AT_9,
            "starts_at": "2026-10-01T00:00:00Z",
        },
    )
    team_b_rule = (
        await admin_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Team B rule", "task_type_code": "task"},
                "owning_unit_id": str(team_b),
                "assignee_user_id": str(other_user.id),
                "rrule": MONDAYS_AT_9,
                "starts_at": "2026-10-01T00:00:00Z",
            },
        )
    ).json()

    caller_id = uuid.uuid4()
    member_client = act_as(
        Actor(
            user_id=caller_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Member",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_WRITE}),
            member_unit_ids=frozenset([team_a]),
        )
    )
    mine_none = (await ok(await member_client.get(f"{BASE}/recurring-task-rules", params={"mine": True})))["data"]
    assert mine_none == []

    # Rule in team_a IS returned under ?mine=true
    team_a_rule = (
        await admin_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Team A rule", "task_type_code": "task"},
                "owning_unit_id": str(team_a),
                "rrule": MONDAYS_AT_9,
                "starts_at": "2026-10-01T00:00:00Z",
            },
        )
    ).json()
    member_client = act_as(
        Actor(
            user_id=caller_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Member",
            permissions=frozenset({permissions.TASK_READ}),
            member_unit_ids=frozenset([team_a]),
        )
    )
    mine_a = (await ok(await member_client.get(f"{BASE}/recurring-task-rules", params={"mine": True})))["data"]
    assert [r["id"] for r in mine_a] == [team_a_rule["id"]]

    # Second org cannot see or patch TEST_ORG_ID's rules
    org2 = uuid.uuid4()
    org2_client = act_as(
        Actor(
            user_id=caller_id,
            organization_id=org2,
            user_type="client_admin",
            name="Other Org",
            is_superuser=True,
        )
    )
    org2_list = (await ok(await org2_client.get(f"{BASE}/recurring-task-rules")))["data"]
    assert org2_list == []
    org2_patch = await org2_client.patch(
        f"{BASE}/recurring-task-rules/{team_b_rule['id']}",
        headers={"If-Match": '"1"'},
        json={"status": "paused"},
    )
    assert org2_patch.status_code == 404
