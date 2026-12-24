"""/internal/workers/without-login-count: active workers without a login for announcements."""
from datetime import date
import uuid

import pytest

from config import settings
from models.worker import Worker
from models.worker_post import WorkerPost
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

URL = "/api/people/v1/internal/workers/without-login-count"
OTHER_ORG = uuid.uuid4()


async def _worker(db_session, code: str, *, org=TEST_ORG_ID, user_id=None, unit_id=None, status="active") -> Worker:
    w = Worker(
        id=uuid.uuid4(),
        organization_id=org,
        worker_code=code,
        first_name="Worker",
        last_name=code,
        work_email=f"{code.lower()}.{uuid.uuid4().hex[:6]}@example.com",
        designation="Staff",
        date_of_joining=date(2025, 1, 1),
        user_id=user_id,
        unit_id=unit_id,
        status=status,
    )
    db_session.add(w)
    await db_session.flush()
    return w


async def test_counts_active_workers_without_login_and_filters_by_units(async_client, db_session):
    unit_a, unit_b, unit_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _worker(db_session, "W1", unit_id=unit_a)  # no login, unit A
    await _worker(db_session, "W2", unit_id=unit_a, user_id=uuid.uuid4())  # has login
    await _worker(db_session, "W3", unit_id=unit_a, status="exited")  # exited
    await _worker(db_session, "W4", unit_id=unit_b, status="probation")  # no login, probation -> active
    w5 = await _worker(db_session, "W5", unit_id=unit_c)  # home unit C, active post in unit A
    db_session.add(
        WorkerPost(
            id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            worker_id=w5.id,
            unit_id=unit_a,
            title="Helper",
            post_type="concurrent",
            start_date=date(2025, 2, 1),
            status="active",
        )
    )
    await _worker(db_session, "W6", org=OTHER_ORG, unit_id=unit_a)  # other org
    await db_session.commit()

    all_res = await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID)})
    assert all_res.status_code == 200, all_res.text
    assert all_res.json() == {"count": 3}  # W1, W4, W5

    unit_a_res = await async_client.get(URL, params=[("organization_id", str(TEST_ORG_ID)), ("unit_id", str(unit_a))])
    assert unit_a_res.status_code == 200, unit_a_res.text
    assert unit_a_res.json() == {"count": 2}  # W1, W5


async def test_requires_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    assert (await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID)})).status_code == 403
    assert (
        await async_client.get(
            URL, params={"organization_id": str(TEST_ORG_ID)}, headers={"X-FBOS-Internal-Token": "s3cret"}
        )
    ).status_code == 200
