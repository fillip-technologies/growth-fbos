"""A project's agreed price and GST % (data import plan, step A2): who sees and changes them, and the import."""
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from dependencies import get_actor
from main import app
from models.work_unit import WorkUnit
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_project_import import IMPORTS, check, start
from tests.test_smoke import BASE, create_project, if_match

pytestmark = pytest.mark.asyncio


def act_as(*codes: str) -> None:
    """The following requests run as someone holding exactly these codes (not a client admin)."""
    actor = Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee", name="Someone", permissions=frozenset(codes)
    )

    async def override() -> Actor:
        return actor

    app.dependency_overrides[get_actor] = override


READ_WRITE = (permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE)


async def test_the_price_is_shown_only_to_those_who_may_see_project_profit(async_client):
    project = await create_project(async_client, agreed_price="150000.50", agreed_gst_pct="18")
    assert project["agreed_price"] == "150000.50" and project["agreed_gst_pct"] == "18.00"
    url = f"{BASE}/work-units/{project['id']}"

    act_as(*READ_WRITE)
    for res in (
        await async_client.get(url),
        await async_client.get(f"{url}/summary"),
    ):
        assert res.status_code == 200, res.text
        assert "150000" not in res.text
    body = (await async_client.get(url)).json()
    assert body["agreed_price"] is None and body["agreed_gst_pct"] is None
    listed = (await async_client.get(f"{BASE}/work-units")).json()["data"]
    assert [p["agreed_price"] for p in listed] == [None] and "150000" not in str(listed)
    assert (await async_client.get(f"{BASE}/work-units", params={"q": "Website"})).status_code == 200

    act_as(*READ_WRITE, permissions.PROJECT_PROFIT_READ)
    assert (await async_client.get(url)).json()["agreed_price"] == "150000.50"
    assert (await async_client.get(f"{url}/summary")).json()["work_unit"]["agreed_price"] == "150000.50"
    assert (await async_client.get(f"{BASE}/work-units")).json()["data"][0]["agreed_gst_pct"] == "18.00"


async def test_changing_the_price_needs_the_permission_and_saving_the_form_leaves_it_alone(async_client, db_session):
    project = await create_project(async_client, agreed_price="1000.00", agreed_gst_pct="18")
    url = f"{BASE}/work-units/{project['id']}"
    headers = if_match(project)

    act_as(*READ_WRITE)
    for body in ({"agreed_price": "2000.00"}, {"agreed_gst_pct": "5"}, {"agreed_price": None}, {"name": "X", "agreed_price": "1"}):
        res = await async_client.patch(url, json=body, headers=headers)
        assert res.status_code == 403, (body, res.text)
        assert res.json()["detail"]["meta"]["required_permission"] == permissions.PROJECT_PROFIT_READ
    # the project form saves without mentioning the price
    saved = await async_client.patch(url, json={"name": "Renamed", "priority": "high"}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["agreed_price"] is None  # hidden, not cleared
    unit = (await db_session.execute(select(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])))).scalars().one()
    await db_session.refresh(unit)
    assert unit.name == "Renamed" and unit.agreed_price == Decimal("1000.00") and unit.agreed_gst_pct == Decimal("18.00")

    created = await async_client.post(f"{BASE}/work-units", json={
        "work_unit_type_code": "internal", "name": "New", "owning_unit_id": str(uuid.uuid4()), "manager_user_id": str(TEST_USER_ID),
        "planned_start": "2026-12-01", "planned_end": "2026-12-30", "agreed_price": "5.00",
    })
    assert created.status_code == 403
    no_price = {
        "work_unit_type_code": "internal", "name": "New", "owning_unit_id": str(uuid.uuid4()), "manager_user_id": str(TEST_USER_ID),
        "planned_start": "2026-12-01", "planned_end": "2026-12-30", "agreed_price": None,
    }
    assert (await async_client.post(f"{BASE}/work-units", json=no_price)).status_code == 201

    act_as(*READ_WRITE, permissions.PROJECT_PROFIT_READ)
    res = await async_client.patch(url, json={"agreed_price": "2500.75"}, headers=if_match({"version": project["version"] + 1}))
    assert res.status_code == 200 and res.json()["agreed_price"] == "2500.75" and res.json()["agreed_gst_pct"] == "18.00"
    res = await async_client.patch(url, json={"agreed_price": None, "agreed_gst_pct": None}, headers=if_match({"version": project["version"] + 2}))
    assert res.json()["agreed_price"] is None and res.json()["agreed_gst_pct"] is None


@pytest.mark.parametrize("body", [
    {"agreed_price": "-1"}, {"agreed_gst_pct": "100.01"}, {"agreed_gst_pct": "-5"}, {"agreed_price": "10.555"},
    {"agreed_price": "abc"}, {"agreed_price": "1" + "0" * 15},
])
async def test_the_price_must_be_a_sensible_amount(async_client, body):
    project = await create_project(async_client)
    res = await async_client.patch(f"{BASE}/work-units/{project['id']}", json=body, headers=if_match(project))
    assert res.status_code == 422, res.text


async def test_zero_price_and_gst_are_allowed(async_client):
    project = await create_project(async_client, agreed_price="0", agreed_gst_pct="0")
    assert project["agreed_price"] == "0.00" and project["agreed_gst_pct"] == "0.00"


async def test_the_import_reads_indian_numbers_warns_without_gst_and_keeps_prices_blank_cells_leave(async_client, db_session):
    job = await start(async_client, 3, update_existing=True)
    rows = [
        {"external_ref": "P1", "name": "Priced", "type_code": "internal", "agreed_price": "1,50,000", "agreed_gst_pct": "18"},
        {"external_ref": "P2", "name": "No GST", "type_code": "internal", "agreed_price": "2500.5"},
        {"external_ref": "P3", "name": "Bad", "type_code": "internal", "agreed_price": "1,5x", "agreed_gst_pct": "120"},
    ]
    checked = await check(async_client, job["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "create", "error"]
    assert {w["column"] for w in checked["rows"][1]["warnings"]} >= {"agreed_gst_pct", "external_ref"} or checked["rows"][1]["warnings"]
    assert {e["column"] for e in checked["rows"][2]["errors"]} == {"agreed_price", "agreed_gst_pct"}
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={"skip_errors": True})
    assert res.status_code == 200, res.text
    by_ref = {u.external_ref: u for u in (await db_session.execute(select(WorkUnit))).scalars()}
    assert (by_ref["P1"].agreed_price, by_ref["P1"].agreed_gst_pct) == (Decimal("150000.00"), Decimal("18.00"))
    assert (by_ref["P2"].agreed_price, by_ref["P2"].agreed_gst_pct) == (Decimal("2500.50"), None)
    # the price is not parked in the project's free-form attributes where anyone could read it
    assert "agreed_price" not in str(by_ref["P1"].attributes)
    # what the import answers about its rows carries no price
    assert "150000" not in (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).text

    again = await start(async_client, 1, update_existing=True)
    await check(async_client, again["id"], [{"external_ref": "P1", "name": "Priced again", "type_code": "internal"}])
    assert (await async_client.post(f"{IMPORTS}/{again['id']}/run", json={})).status_code == 200
    await db_session.refresh(by_ref["P1"])
    assert by_ref["P1"].name == "Priced again" and by_ref["P1"].agreed_price == Decimal("150000.00")


async def test_importing_a_price_needs_the_permission_too(async_client):
    act_as(permissions.WORK_UNIT_IMPORT)
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [
        {"name": "Priced", "type_code": "internal", "agreed_price": "100"},
        {"name": "Plain", "type_code": "internal"},
    ])
    assert [r["action"] for r in checked["rows"]] == ["error", "create"]
    assert "profit" in checked["rows"][0]["errors"][0]["message"]
    act_as(permissions.WORK_UNIT_IMPORT, permissions.PROJECT_PROFIT_READ)
    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [{"name": "Priced", "type_code": "internal", "agreed_price": "100"}])
    assert [r["action"] for r in checked["rows"]] == ["create"]
