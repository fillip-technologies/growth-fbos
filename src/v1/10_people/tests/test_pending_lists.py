"""Company-wide lists of what waits for a decision (gap plan R8), with each employee's name."""
import uuid

import pytest
from httpx import AsyncClient

from dependencies import get_actor
from main import app
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _worker(client: AsyncClient, first: str, last: str | None) -> str:
    body = {"first_name": first, "work_email": f"{first.lower()}.{uuid.uuid4().hex[:6]}@company.com",
            "designation": "Engineer", "date_of_joining": "2025-01-01"}
    if last:
        body["last_name"] = last
    res = await client.post("/v1/workers", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def test_pending_overtime_regularisations_and_bonuses_across_the_company(async_client: AsyncClient):
    asha, ravi = await _worker(async_client, "Asha", "Rao"), await _worker(async_client, "Ravi", None)
    for wid in (asha, ravi):
        ot = await async_client.post("/v1/overtime/claims", json={"worker_id": wid, "work_date": "2026-11-03", "raw_extra_minutes": 90})
        assert ot.status_code == 201, ot.text
    reg = await async_client.post("/v1/attendance/regularizations", json={
        "worker_id": asha, "work_date": "2026-11-04", "requested_clock_in": "2026-11-04T09:30:00",
        "requested_clock_out": "2026-11-04T18:00:00", "reason": "Forgot to clock in",
    })
    assert reg.status_code == 201, reg.text
    bonus = await async_client.post(f"/api/people/v1/workers/{ravi}/bonuses", json={"amount": 5000, "reason": "Shipped early"})
    assert bonus.status_code == 201, bonus.text

    claims = (await async_client.get("/v1/overtime/claims", params={"status": "pending"})).json()
    assert sorted((c["worker_id"], c["worker_name"]) for c in claims) == sorted([(asha, "Asha Rao"), (ravi, "Ravi")])
    first = claims[0]
    assert (await async_client.patch(f"/v1/overtime/claims/{first['id']}/approve?approved=true")).status_code == 200
    assert len((await async_client.get("/v1/overtime/claims", params={"status": "pending"})).json()) == 1

    regs = (await async_client.get("/v1/attendance/regularizations", params={"status": "pending"})).json()
    assert [(r["worker_id"], r["worker_name"]) for r in regs] == [(asha, "Asha Rao")]

    bonuses = (await async_client.get("/api/people/v1/bonuses", params={"status": "pending"})).json()
    assert [(b["worker_id"], b["worker_name"], b["status"]) for b in bonuses] == [(ravi, "Ravi", "pending")]


async def test_the_lists_need_the_permission_that_decides(async_client: AsyncClient):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Reader",
        permissions=frozenset({"people.attendance.read", "people.compensation.read"}),
    )
    for path in ("/v1/overtime/claims", "/v1/attendance/regularizations", "/api/people/v1/bonuses"):
        assert (await async_client.get(path)).status_code == 403, path
