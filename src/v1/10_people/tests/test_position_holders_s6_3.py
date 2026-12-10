"""Tests for S6-3: People /internal/positions/{position_id}/holders."""

from datetime import date
import uuid

import pytest

from models import Worker
from models.job_architecture import Position
from models.worker_post import WorkerPost
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_position_holders_internal_ordering_status_and_tenant_isolation(async_client, db_session):
    pos_id = uuid.uuid4()
    other_org = uuid.uuid4()
    u_primary = uuid.uuid4()
    u_concurrent = uuid.uuid4()
    u_ended = uuid.uuid4()
    u_inactive = uuid.uuid4()
    u_other_org = uuid.uuid4()

    db_session.add(
        Position(
            id=pos_id,
            organization_id=TEST_ORG_ID,
            position_code="POS-SEO-1",
            title="SEO Lead",
            unit_id=uuid.uuid4(),
            effective_from=date(2026, 1, 1),
        )
    )
    w_primary = Worker(organization_id=TEST_ORG_ID, user_id=u_primary, first_name="Primary", last_name="One", worker_code="E1", work_email="e1@test.local", designation="SEO", date_of_joining=date(2026, 1, 1), status="active")
    w_conc = Worker(organization_id=TEST_ORG_ID, user_id=u_concurrent, first_name="Concurrent", last_name="Two", worker_code="E2", work_email="e2@test.local", designation="SEO", date_of_joining=date(2026, 1, 1), status="probation")
    w_ended = Worker(organization_id=TEST_ORG_ID, user_id=u_ended, first_name="Ended", last_name="Three", worker_code="E3", work_email="e3@test.local", designation="SEO", date_of_joining=date(2026, 1, 1), status="active")
    w_inactive = Worker(organization_id=TEST_ORG_ID, user_id=u_inactive, first_name="Terminated", last_name="Four", worker_code="E4", work_email="e4@test.local", designation="SEO", date_of_joining=date(2026, 1, 1), status="exited")
    w_other = Worker(organization_id=other_org, user_id=u_other_org, first_name="Other", last_name="Org", worker_code="E5", work_email="e5@test.local", designation="SEO", date_of_joining=date(2026, 1, 1), status="active")
    db_session.add_all([w_primary, w_conc, w_ended, w_inactive, w_other])
    await db_session.flush()

    unit_a = uuid.uuid4()
    db_session.add_all([
        WorkerPost(organization_id=TEST_ORG_ID, worker_id=w_conc.id, post_type="concurrent", title="SEO", unit_id=unit_a, position_id=pos_id, start_date=date(2026, 1, 1), status="active"),
        WorkerPost(organization_id=TEST_ORG_ID, worker_id=w_primary.id, post_type="primary", title="SEO", unit_id=unit_a, position_id=pos_id, start_date=date(2026, 2, 1), status="active"),
        WorkerPost(organization_id=TEST_ORG_ID, worker_id=w_ended.id, post_type="primary", title="Old SEO", unit_id=unit_a, position_id=pos_id, start_date=date(2025, 1, 1), status="ended"),
        WorkerPost(organization_id=TEST_ORG_ID, worker_id=w_inactive.id, post_type="primary", title="Left", unit_id=unit_a, position_id=pos_id, start_date=date(2025, 1, 1), status="active"),
        WorkerPost(organization_id=other_org, worker_id=w_other.id, post_type="primary", title="Rival", unit_id=unit_a, position_id=pos_id, start_date=date(2026, 1, 1), status="active"),
    ])
    await db_session.commit()

    res = await async_client.get(
        f"/api/people/v1/internal/positions/{pos_id}/holders",
        params={"organization_id": str(TEST_ORG_ID)},
    )
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert [r["user_id"] for r in rows] == [str(u_primary), str(u_concurrent)]
    assert rows[0]["post_type"] == "primary"

    # Cross-org gets empty holders for unrelated org
    other_res = await async_client.get(
        f"/api/people/v1/internal/positions/{pos_id}/holders",
        params={"organization_id": str(uuid.uuid4())},
    )
    assert other_res.status_code == 200
    assert other_res.json()["data"] == []
