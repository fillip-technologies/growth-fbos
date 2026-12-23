"""How many projects were made from each contract (project money view, data import plan D)."""
import uuid

import pytest

from tests.conftest import TEST_ORG_ID
from tests.test_team_cost_import import project

pytestmark = pytest.mark.asyncio


async def test_contract_project_counts_count_every_project_of_each_contract(async_client, db_session):
    contract_a, contract_b, empty = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for index, contract in enumerate((contract_a, contract_a, contract_b)):
        unit = await project(db_session, code=f"PC-{index}")
        unit.contract_id = contract
    other = await project(db_session, code="PC-X", org=uuid.uuid4())
    other.contract_id = contract_a
    await db_session.commit()
    url = "/api/delivery/v1/internal/contracts/project-counts"
    res = await async_client.get(url, params=[("organization_id", str(TEST_ORG_ID)), *(("contract_id", str(c)) for c in (contract_a, contract_b, empty))])
    assert res.status_code == 200, res.text
    assert {r["contract_id"]: r["projects"] for r in res.json()["data"]} == {str(contract_a): 2, str(contract_b): 1, str(empty): 0}
    too_many = await async_client.get(url, params=[("organization_id", str(TEST_ORG_ID)), *(("contract_id", str(uuid.uuid4())) for _ in range(201))])
    assert too_many.status_code == 422


async def test_contract_project_counts_need_the_internal_token(async_client, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "contract_id": str(uuid.uuid4())}
    url = "/api/delivery/v1/internal/contracts/project-counts"
    assert (await async_client.get(url, params=params)).status_code == 403
    assert (await async_client.get(url, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


async def test_workstreams_of_a_project_are_not_counted_as_projects(async_client, db_session):
    contract = uuid.uuid4()
    main = await project(db_session, code="MAIN-1")
    main.contract_id = contract
    for index in range(2):  # workstreams copy their project's contract
        stream = await project(db_session, code=f"MAIN-1-WS{index}")
        stream.contract_id = contract
        stream.parent_work_unit_id = main.id
    await db_session.commit()
    res = await async_client.get(
        "/api/delivery/v1/internal/contracts/project-counts", params={"organization_id": str(TEST_ORG_ID), "contract_id": str(contract)}
    )
    assert res.json()["data"] == [{"contract_id": str(contract), "projects": 1}]


WORKSTREAMS = "/api/delivery/v1/internal/work-units/workstreams"


async def test_workstreams_of_projects_are_listed_at_every_depth_with_what_decides_their_income(async_client, db_session):
    contract, other_contract = uuid.uuid4(), uuid.uuid4()
    main = await project(db_session, code="WS-MAIN")
    main.contract_id = contract
    lone = await project(db_session, code="WS-LONE")
    stream = await project(db_session, code="WS-1")
    stream.parent_work_unit_id, stream.contract_id = main.id, contract
    deep = await project(db_session, code="WS-1-1")
    deep.parent_work_unit_id, deep.contract_id, deep.agreed_price = stream.id, other_contract, 5000
    foreign = await project(db_session, code="WS-X", org=uuid.uuid4())
    foreign.parent_work_unit_id = main.id
    await db_session.commit()
    res = await async_client.get(WORKSTREAMS, params=[("organization_id", str(TEST_ORG_ID)), ("work_unit_id", str(main.id)), ("work_unit_id", str(lone.id))])
    assert res.status_code == 200, res.text
    rows = {r["work_unit_id"]: r for r in res.json()["data"]}
    assert rows[str(lone.id)] == {"work_unit_id": str(lone.id), "workstreams": [], "too_many": False}
    found = {w["id"]: w for w in rows[str(main.id)]["workstreams"]}
    assert set(found) == {str(stream.id), str(deep.id)}  # not another company's
    assert found[str(stream.id)] == {"id": str(stream.id), "contract_id": str(contract), "has_price": False}
    assert found[str(deep.id)] == {"id": str(deep.id), "contract_id": str(other_contract), "has_price": True}
    assert rows[str(main.id)]["too_many"] is False


async def test_too_many_workstreams_are_said_not_cut(async_client, db_session, monkeypatch):
    from routes import internal

    monkeypatch.setattr(internal, "MAX_WORKSTREAMS_PER_PROJECT", 2)
    main = await project(db_session, code="WS-BIG")
    for index in range(3):
        stream = await project(db_session, code=f"WS-BIG-{index}")
        stream.parent_work_unit_id = main.id
    await db_session.commit()
    res = await async_client.get(WORKSTREAMS, params={"organization_id": str(TEST_ORG_ID), "work_unit_id": str(main.id)})
    row = res.json()["data"][0]
    assert row["too_many"] is True and row["workstreams"] == []


async def test_workstream_list_needs_the_internal_token_and_at_most_200_projects(async_client, monkeypatch):
    from config import settings

    too_many = [("organization_id", str(TEST_ORG_ID)), *(("work_unit_id", str(uuid.uuid4())) for _ in range(201))]
    assert (await async_client.get(WORKSTREAMS, params=too_many)).status_code == 422
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "work_unit_id": str(uuid.uuid4())}
    assert (await async_client.get(WORKSTREAMS, params=params)).status_code == 403
    assert (await async_client.get(WORKSTREAMS, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


async def test_workstreams_nested_deeper_than_read_are_said_not_cut(async_client, db_session, monkeypatch):
    from routes import internal

    monkeypatch.setattr(internal, "MAX_WORKSTREAM_DEPTH", 1)
    main = await project(db_session, code="WS-DEEP")
    child = await project(db_session, code="WS-DEEP-1")
    child.parent_work_unit_id = main.id
    grandchild = await project(db_session, code="WS-DEEP-1-1")
    grandchild.parent_work_unit_id = child.id
    await db_session.commit()
    row = (await async_client.get(WORKSTREAMS, params={"organization_id": str(TEST_ORG_ID), "work_unit_id": str(main.id)})).json()["data"][0]
    assert row["too_many"] is True and row["workstreams"] == []
