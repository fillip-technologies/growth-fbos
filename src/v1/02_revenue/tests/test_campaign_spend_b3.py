"""B3: who pays a campaign's ad spend, and spend per project per calendar month."""

import uuid

import pytest

from dependencies import get_actor
from main import app
from models.client import Client
from permissions import CAMPAIGN_READ
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def _client(db_session) -> Client:
    client = Client(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code=f"CL-{uuid.uuid4().hex[:6]}",
        name="Bright Dental",
        legal_name="Bright Dental Pvt Ltd",
        client_type="sme",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.commit()
    return client


async def _campaign(async_client, **fields) -> dict:
    res = await async_client.post(f"{BASE}/campaigns", json={"platform": "meta", **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def _spend(async_client, campaign_id: str, day: str, amount: float) -> None:
    res = await async_client.post(f"{BASE}/campaigns/{campaign_id}/daily", json={"metric_date": day, "spend": amount})
    assert res.status_code == 200, res.text


async def test_spend_paid_by_defaults_and_changes(async_client, db_session):
    client = await _client(db_session)

    ours = await _campaign(async_client, name="Our leads", spend_paid_by="client")
    assert ours["spend_paid_by"] == "agency"  # our own campaigns are always paid by us

    theirs = await _campaign(async_client, name="Their leads", client_id=str(client.id))
    assert theirs["spend_paid_by"] == "client"

    res = await async_client.patch(
        f"{BASE}/campaigns/{theirs['id']}",
        json={"spend_paid_by": "agency"},
        headers={"If-Match": f'"{theirs["version"]}"'},
    )
    assert res.status_code == 200, res.text
    assert res.json()["spend_paid_by"] == "agency"

    res = await async_client.patch(
        f"{BASE}/campaigns/{ours['id']}",
        json={"spend_paid_by": "client"},
        headers={"If-Match": f'"{ours["version"]}"'},
    )
    assert res.json()["spend_paid_by"] == "agency"

    bad = await async_client.post(f"{BASE}/campaigns", json={"name": "x", "platform": "meta", "spend_paid_by": "us"})
    assert bad.status_code == 422


async def test_monthly_spend_per_project_and_month(async_client, db_session):
    client = await _client(db_session)
    project = str(uuid.uuid4())
    other_project = str(uuid.uuid4())

    rebilled = await _campaign(
        async_client, name="Meta leads", client_id=str(client.id), project_id=project, spend_paid_by="agency"
    )
    direct = await _campaign(async_client, name="Google search", client_id=str(client.id), project_id=project)
    elsewhere = await _campaign(async_client, name="Other", client_id=str(client.id), project_id=other_project)

    await _spend(async_client, rebilled["id"], "2026-11-30", 100)
    await _spend(async_client, rebilled["id"], "2026-12-01", 1000)
    await _spend(async_client, rebilled["id"], "2026-12-31", 500.5)
    await _spend(async_client, direct["id"], "2026-12-15", 300)
    await _spend(async_client, direct["id"], "2027-01-02", 50)
    await _spend(async_client, elsewhere["id"], "2026-12-10", 999)

    res = await async_client.get(
        f"{BASE}/campaigns/monthly-spend", params={"from": "2026-12", "to": "2027-01", "project_id": project}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["from_month"] == "2026-12" and body["to_month"] == "2027-01"
    assert [m["month"] for m in body["months"]] == ["2026-12", "2027-01"]

    dec = body["months"][0]
    assert dec["period_start"] == "2026-12-01" and dec["period_end"] == "2026-12-31"
    assert dec["project_id"] == project and dec["client_id"] == str(client.id)
    assert dec["spend"] == 1800.5
    assert dec["spend_paid_by_agency"] == 1500.5
    assert dec["spend_paid_by_client"] == 300
    assert {c["campaign_id"]: c["spend"] for c in dec["campaigns"]} == {rebilled["id"]: 1500.5, direct["id"]: 300}

    jan = body["months"][1]
    assert jan["spend"] == 50 and jan["spend_paid_by_agency"] == 0

    both = await async_client.get(
        f"{BASE}/campaigns/monthly-spend",
        params=[("from", "2026-12"), ("to", "2026-12"), ("project_id", project), ("project_id", other_project)],
    )
    assert {m["project_id"] for m in both.json()["months"]} == {project, other_project}

    by_client = await async_client.get(
        f"{BASE}/campaigns/monthly-spend", params={"from": "2026-11", "to": "2026-11", "client_id": str(client.id)}
    )
    assert [m["spend"] for m in by_client.json()["months"]] == [100]

    other_org = await async_client.get(
        f"{BASE}/campaigns/monthly-spend",
        params={"from": "2026-12", "to": "2026-12"},
        headers={"X-Organization-Id": str(uuid.uuid4())},
    )
    assert other_org.status_code == 200 and other_org.json()["months"] == []


async def test_monthly_spend_checks_months_and_permission(async_client):
    path = f"{BASE}/campaigns/monthly-spend"
    assert (await async_client.get(path, params={"from": "2026-13", "to": "2027-01"})).status_code == 422
    assert (await async_client.get(path, params={"from": "2026-12"})).status_code == 422
    backwards = await async_client.get(path, params={"from": "2027-01", "to": "2026-12"})
    assert backwards.status_code == 422 and "MONTH_RANGE_INVALID" in backwards.text
    too_long = await async_client.get(path, params={"from": "2025-01", "to": "2027-01"})
    assert too_long.status_code == 422

    orig = app.dependency_overrides[get_actor]
    try:
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="NoAccess",
            is_superuser=False,
            permissions=frozenset(),
        )
        assert (await async_client.get(path, params={"from": "2026-12", "to": "2026-12"})).status_code == 403
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Reader",
            is_superuser=False,
            permissions=frozenset({CAMPAIGN_READ}),
        )
        assert (await async_client.get(path, params={"from": "2026-12", "to": "2026-12"})).status_code == 200
    finally:
        app.dependency_overrides[get_actor] = orig
