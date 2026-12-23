"""Employees' names by id, for the project money view (data import plan, D): no pay in the answer."""
import uuid

import pytest

from config import settings
from tests.conftest import TEST_ORG_ID
from tests.test_team_cost import OTHER_ORG, salary, worker

pytestmark = pytest.mark.asyncio

NAMES = "/api/people/v1/internal/workers/names"


async def test_names_by_id_with_no_pay_other_companies_left_out_and_a_limit(async_client, db_session):
    mine, theirs = await worker(db_session, "EMP-1", name=("Asha", "Rao")), await worker(db_session, "EMP-9", org=OTHER_ORG)
    await salary(db_session, mine, "1200000", "2020-01-01")
    res = await async_client.get(NAMES, params=[("organization_id", str(TEST_ORG_ID)), ("worker_id", str(mine.id)), ("worker_id", str(theirs.id))])
    assert res.status_code == 200, res.text
    assert res.json() == {"data": [{"worker_id": str(mine.id), "name": "Asha Rao", "code": "EMP-1"}]}
    assert "1200000" not in res.text
    many = [("organization_id", str(TEST_ORG_ID)), *(("worker_id", str(uuid.uuid4())) for _ in range(201))]
    assert (await async_client.get(NAMES, params=many)).status_code == 422


async def test_names_need_the_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "worker_id": str(uuid.uuid4())}
    assert (await async_client.get(NAMES, params=params)).status_code == 403
    assert (await async_client.get(NAMES, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200
