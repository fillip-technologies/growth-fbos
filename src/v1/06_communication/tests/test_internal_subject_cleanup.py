"""Tests for Communication internal subject impact & cleanup endpoints (DEL-5)."""

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.notification import Delivery, DeliveryAttempt, InboxItem, Notification
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def _seed_notification(db: AsyncSession, org_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID):
    n = Notification(
        organization_id=org_id,
        event_type="task.assigned",
        subject_type=subject_type,
        subject_id=subject_id,
    )
    db.add(n)
    await db.flush()
    d = Delivery(notification_id=n.id, address="u@example.com", channel_type="email")
    db.add(d)
    await db.flush()
    db.add(DeliveryAttempt(delivery_id=d.id, attempt_no=1, success=True))
    db.add(InboxItem(notification_id=n.id, user_id=TEST_USER_ID, title="Assigned", body="Task assigned"))
    await db.commit()


async def test_impact_and_delete_notifications_with_aliases_and_org_isolation(async_client, db_session: AsyncSession):
    wu_id = uuid.uuid4()
    await _seed_notification(db_session, TEST_ORG_ID, "delivery.work_unit", wu_id)
    await _seed_notification(db_session, TEST_ORG_ID, "project", wu_id)
    await _seed_notification(db_session, OTHER_ORG_ID, "work_unit", wu_id)

    impact = await async_client.get(
        f"{BASE}/work_unit/{wu_id}/impact", params={"organization_id": str(TEST_ORG_ID)}
    )
    assert impact.status_code == 200
    data = impact.json()
    deletes = {r["kind"]: r["count"] for r in data["deletes"]}
    assert deletes == {"notifications": 2}
    assert data["unlinks"] == []

    res = await async_client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 204
    res2 = await async_client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res2.status_code == 204

    assert (await db_session.execute(select(func.count()).select_from(Notification).where(Notification.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(InboxItem))).scalar_one() == 1
    assert (await db_session.execute(select(func.count()).select_from(Notification).where(Notification.organization_id == OTHER_ORG_ID))).scalar_one() == 1


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "comm-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/task/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/task/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "comm-secret"},
    )
    assert r_ok.status_code == 200
