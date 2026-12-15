"""
Linking a project made without its contract to it later (B1): from the customer page, Projects or
an import, a project can be tied to its contract once, and then everything that finds a sale's
project by its contract finds it.
"""
import uuid

import httpx
import pytest
from sqlalchemy import select

from models.work_unit import WorkUnit
from models.work_unit_tracking import StatusHistory
from services.revenue_client import ContractRef, RevenueClient, RevenueUnavailableError
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio

CUSTOMER = uuid.uuid4()
AUTH = {"Authorization": "Bearer user-token"}


async def _link(client, project: dict, contract_id: uuid.UUID, version: dict | None = None) -> httpx.Response:
    return await client.put(
        f"{BASE}/work-units/{project['id']}/contract",
        json={"contract_id": str(contract_id)},
        headers={**AUTH, **(if_match(project) if version is None else version)},
    )


def _stream(name: str) -> dict:
    return {"name": name, "owning_unit_id": str(uuid.uuid4()), "manager_user_id": str(uuid.uuid4())}


async def _error(response: httpx.Response, status: int) -> dict:
    assert response.status_code == status, response.text
    return response.json()["detail"]


async def test_a_project_is_linked_with_its_workstreams(async_client, db_session, fake_revenue):
    opportunity = uuid.uuid4()
    contract = fake_revenue.add_contract(CUSTOMER, status="pending_signature", contract_no="CT-2026-0007", opportunity_id=opportunity)
    project = await create_project(
        async_client, name="Acme launch", client_id=str(CUSTOMER), workstreams=[_stream("Website"), _stream("Campaign")]
    )

    linked = await ok(await _link(async_client, project, contract.id))

    assert linked["contract"] == {"id": str(contract.id)}
    assert linked["version"] == project["version"] + 1
    # The contract was read as the caller, in the organization they act in.
    assert fake_revenue.contract_calls == [("Bearer user-token", TEST_ORG_ID, contract.id)]

    units = (await db_session.execute(select(WorkUnit).where(WorkUnit.organization_id == TEST_ORG_ID))).scalars().all()
    assert len(units) == 3
    for unit in units:
        await db_session.refresh(unit)
        assert unit.contract_id == contract.id
        # No deal on the contract: the sale is its opportunity, as the website names it.
        assert unit.deal_id == opportunity

    history = (await db_session.execute(
        select(StatusHistory).where(StatusHistory.work_unit_id == uuid.UUID(project["id"]))
        .order_by(StatusHistory.changed_at.desc())
    )).scalars().first()
    assert history.reason == "Linked to contract CT-2026-0007"
    assert history.from_status == history.to_status == project["status"]
    assert history.changed_by is not None

    # Everything that finds the sale's project by its contract now finds it.
    found = (await ok(await async_client.get(
        f"{BASE}/work-units", params={"contract_id": str(contract.id), "top_level": "true"}
    )))["data"]
    assert [p["id"] for p in found] == [project["id"]]


async def test_a_sale_the_project_was_given_is_kept(async_client, db_session, fake_revenue):
    given, contract_deal = uuid.uuid4(), uuid.uuid4()
    contract = fake_revenue.add_contract(CUSTOMER, deal_id=contract_deal, opportunity_id=uuid.uuid4())
    kept = await create_project(async_client, client_id=str(CUSTOMER), deal_id=str(given))
    await ok(await _link(async_client, kept, contract.id))
    assert (await db_session.get(WorkUnit, uuid.UUID(kept["id"]))).deal_id == given

    other_contract = fake_revenue.add_contract(CUSTOMER, deal_id=contract_deal, opportunity_id=uuid.uuid4())
    fresh = await create_project(async_client, client_id=str(CUSTOMER))
    await ok(await _link(async_client, fresh, other_contract.id))
    assert (await db_session.get(WorkUnit, uuid.UUID(fresh["id"]))).deal_id == contract_deal


async def test_a_workstream_follows_its_project(async_client, fake_revenue):
    contract = fake_revenue.add_contract(CUSTOMER)
    project = await create_project(async_client, client_id=str(CUSTOMER))
    stream = await create_project(async_client, name="Hosting", parent_work_unit_id=project["id"])

    body = await _error(await _link(async_client, stream, contract.id), 422)
    assert body["code"] == "WORKSTREAM_FOLLOWS_PROJECT"
    assert body["meta"] == {"project_id": project["id"]}
    assert fake_revenue.contract_calls == []


async def test_a_linked_project_is_not_linked_again(async_client, fake_revenue):
    first, second = fake_revenue.add_contract(CUSTOMER), fake_revenue.add_contract(CUSTOMER)
    project = await create_project(async_client, client_id=str(CUSTOMER), contract_id=str(first.id))

    body = await _error(await _link(async_client, project, second.id), 409)
    assert body["code"] == "PROJECT_ALREADY_HAS_CONTRACT"
    assert body["meta"] == {"contract_id": str(first.id)}


async def test_a_contract_the_caller_may_not_see_is_not_found(async_client, db_session, fake_revenue):
    project = await create_project(async_client, client_id=str(CUSTOMER))

    body = await _error(await _link(async_client, project, uuid.uuid4()), 404)
    assert body["code"] == "CONTRACT_NOT_FOUND"
    assert (await db_session.get(WorkUnit, uuid.UUID(project["id"]))).contract_id is None


async def test_the_contract_must_be_the_projects_customers(async_client, fake_revenue):
    contract = fake_revenue.add_contract(uuid.uuid4())
    project = await create_project(async_client, client_id=str(CUSTOMER))
    assert (await _error(await _link(async_client, project, contract.id), 422))["code"] == "CONTRACT_CUSTOMER_MISMATCH"

    internal = await create_project(async_client, name="No customer")
    assert (await _error(await _link(async_client, internal, contract.id), 422))["code"] == "CONTRACT_CUSTOMER_MISMATCH"


@pytest.mark.parametrize("status", ["draft", "completed", "terminated", "expired"])
async def test_only_a_contract_waiting_or_running_is_linked(async_client, fake_revenue, status):
    contract = fake_revenue.add_contract(CUSTOMER, status=status)
    project = await create_project(async_client, client_id=str(CUSTOMER))

    body = await _error(await _link(async_client, project, contract.id), 409)
    assert body["code"] == "CONTRACT_NOT_LINKABLE"
    assert body["meta"] == {"status": status}


async def test_a_contract_delivered_by_another_project_is_refused(async_client, fake_revenue):
    contract = fake_revenue.add_contract(CUSTOMER)
    other = await create_project(async_client, name="Made from the contract", client_id=str(CUSTOMER), contract_id=str(contract.id))
    project = await create_project(async_client, client_id=str(CUSTOMER))

    body = await _error(await _link(async_client, project, contract.id), 409)
    assert body["code"] == "CONTRACT_ALREADY_HAS_PROJECT"
    assert body["meta"] == {"work_unit_id": other["id"], "code": other["code"]}


async def test_a_stale_version_is_refused(async_client, fake_revenue):
    contract = fake_revenue.add_contract(CUSTOMER)
    project = await create_project(async_client, client_id=str(CUSTOMER))

    stale = await _link(async_client, project, contract.id, {"If-Match": f'"{project["version"] + 5}"'})
    assert (await _error(stale, 412))["code"] == "VERSION_CONFLICT"
    missing = await _link(async_client, project, contract.id, {})
    assert (await _error(missing, 428))["code"] == "PRECONDITION_REQUIRED"
    assert fake_revenue.contract_calls == []


async def test_nothing_is_linked_when_the_contract_cannot_be_checked(async_client, db_session, fake_revenue):
    contract = fake_revenue.add_contract(CUSTOMER)
    project = await create_project(async_client, client_id=str(CUSTOMER), workstreams=[_stream("Website")])
    fake_revenue.unavailable = True

    body = await _error(await _link(async_client, project, contract.id), 503)
    assert body["code"] == "REVENUE_UNAVAILABLE"
    for unit in (await db_session.execute(select(WorkUnit))).scalars().all():
        await db_session.refresh(unit)
        assert unit.contract_id is None
    assert (await ok(await async_client.get(f"{BASE}/work-units/{project['id']}")))["version"] == project["version"]


# --- The revenue client --------------------------------------------------------


def _client(handler) -> RevenueClient:
    return RevenueClient(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://revenue"), "internal-secret")


async def test_the_client_reads_the_contract_with_the_callers_credentials():
    contract_id, client_id, opportunity = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={
            "id": str(contract_id), "contract_no": "CT-2026-0009", "status": "active",
            "client": {"id": str(client_id), "name": "Acme"}, "deal_id": None, "opportunity_id": str(opportunity),
        })

    found = await _client(handler).contract("Bearer user-token", TEST_ORG_ID, contract_id)

    assert found == ContractRef(
        id=contract_id, contract_no="CT-2026-0009", status="active", client_id=client_id, opportunity_id=opportunity
    )
    assert seen[0].url.path == f"/api/revenue/v1/contracts/{contract_id}"
    assert seen[0].headers["Authorization"] == "Bearer user-token"
    assert seen[0].headers["X-Organization-Id"] == str(TEST_ORG_ID)
    # Read as the caller, never with the services' own token.
    assert "X-FBOS-Internal-Token" not in seen[0].headers


@pytest.mark.parametrize("status", [403, 404])
async def test_a_contract_revenue_wont_show_is_none(status):
    found = await _client(lambda request: httpx.Response(status, json={"code": "X"})).contract("Bearer t", TEST_ORG_ID, uuid.uuid4())
    assert found is None


@pytest.mark.parametrize("response", [httpx.Response(500), httpx.Response(401), httpx.Response(200, json={"id": "x"})])
async def test_revenue_failing_or_answering_oddly_is_unavailable(response):
    with pytest.raises(RevenueUnavailableError):
        await _client(lambda request: response).contract("Bearer t", TEST_ORG_ID, uuid.uuid4())


async def test_revenue_unreachable_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(RevenueUnavailableError):
        await _client(handler).contract("Bearer t", TEST_ORG_ID, uuid.uuid4())
    with pytest.raises(RevenueUnavailableError):
        await RevenueClient(None, "").contract("Bearer t", TEST_ORG_ID, uuid.uuid4())
