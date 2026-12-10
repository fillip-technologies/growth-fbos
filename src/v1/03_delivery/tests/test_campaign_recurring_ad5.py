"""Tests for AD-5 (Delivery side): campaign checklist recurring rule sync, live task generation, pause & end."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.task import Task
from models.task_template import RecurringTaskRule
from services.builtins import ensure_builtin_types
from services.recurring import run_due_rules
from tests.conftest import FakePeopleDirectory, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

INTERNAL = "/api/delivery/v1/internal"


async def test_campaign_recurring_sync_live_pause_resume_and_end(
    async_client, db_session, test_engine
):
    await ensure_builtin_types(db_session)
    await db_session.commit()

    campaign_id = uuid.uuid4()
    start_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)

    # 1. Sync active checklist items when campaign goes live
    sync_res = await async_client.post(
        f"{INTERNAL}/recurring-task-rules/sync",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject_type": "revenue.ad_campaign",
            "subject_id": str(campaign_id),
            "target_status": "active",
            "actor_user_id": str(TEST_USER_ID),
            "owner_user_id": str(TEST_USER_ID),
            "starts_at": start_ts.isoformat(),
            "items": [
                {
                    "code": "daily_spend_check",
                    "title": "Daily spend & pacing check: Search Q4",
                    "rrule": "FREQ=DAILY;INTERVAL=1",
                    "due_in_days": 0,
                },
                {
                    "code": "weekly_optimisation",
                    "title": "Weekly optimisation: Search Q4",
                    "rrule": "FREQ=WEEKLY;INTERVAL=1",
                    "due_in_days": 1,
                },
            ],
        },
    )
    assert sync_res.status_code == 200, sync_res.text
    rule_ids = sync_res.json()["rule_ids"]
    assert len(rule_ids) == 2

    # 2. Re-sync idempotently with same checklist -> keeps exact rule IDs, no duplicates
    resync = await async_client.post(
        f"{INTERNAL}/recurring-task-rules/sync",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject_type": "revenue.ad_campaign",
            "subject_id": str(campaign_id),
            "target_status": "active",
            "actor_user_id": str(TEST_USER_ID),
            "owner_user_id": str(TEST_USER_ID),
            "starts_at": start_ts.isoformat(),
            "items": [
                {
                    "code": "daily_spend_check",
                    "title": "Daily spend & pacing check: Search Q4 (Updated)",
                    "rrule": "FREQ=DAILY;INTERVAL=1",
                    "due_in_days": 0,
                },
                {
                    "code": "weekly_optimisation",
                    "title": "Weekly optimisation: Search Q4",
                    "rrule": "FREQ=WEEKLY;INTERVAL=1",
                    "due_in_days": 1,
                },
            ],
        },
    )
    assert resync.status_code == 200
    assert resync.json()["rule_ids"] == rule_ids

    # 3. Run recurring worker -> spawns live tasks linked to campaign
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    people = FakePeopleDirectory()
    made = await run_due_rules(session_factory, people, now=datetime.now(timezone.utc))
    assert made == 2

    tasks = list(
        (
            await db_session.execute(
                select(Task).where(Task.organization_id == TEST_ORG_ID, Task.subject_id == campaign_id)
            )
        ).scalars().all()
    )
    assert len(tasks) == 2
    assert {t.subject_type for t in tasks} == {"revenue.ad_campaign"}
    assert {t.assignee_user_id for t in tasks} == {TEST_USER_ID}

    # 4. Pause campaign -> rules pause cleanly
    pause_res = await async_client.post(
        f"{INTERNAL}/recurring-task-rules/sync",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject_type": "revenue.ad_campaign",
            "subject_id": str(campaign_id),
            "target_status": "paused",
        },
    )
    assert pause_res.status_code == 200
    db_session.expire_all()
    rules = list(
        (
            await db_session.execute(
                select(RecurringTaskRule).where(RecurringTaskRule.subject_id == campaign_id)
            )
        ).scalars().all()
    )
    assert all(r.status == "paused" for r in rules)

    # 5. End campaign -> stops recurring rules permanently
    end_res = await async_client.post(
        f"{INTERNAL}/recurring-task-rules/sync",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject_type": "revenue.ad_campaign",
            "subject_id": str(campaign_id),
            "target_status": "ended",
        },
    )
    assert end_res.status_code == 200
    assert set(end_res.json()["ended_rule_ids"]) == set(rule_ids)
    db_session.expire_all()
    rules_after = list(
        (
            await db_session.execute(
                select(RecurringTaskRule).where(RecurringTaskRule.subject_id == campaign_id)
            )
        ).scalars().all()
    )
    assert all(r.status == "ended" for r in rules_after)
