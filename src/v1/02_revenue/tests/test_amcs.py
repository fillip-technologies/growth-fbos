"""Tests for A5: AMC list/detail, PATCH before/after billing, covered items & device uniqueness, declines list, tenant, guards."""

from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy import select

from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.amc import AmcDecline
from models.contract import ContractPaymentTerm, ContractTerm
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_amc_onboarding import _make_accepted_quote, _setup_catalog
from tests.test_finance_flow import TODAY, key
from tests.test_sales_flow import BASE

OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")


async def _onboard_with_amc(client: httpx.AsyncClient, db_session, fake_documents, *, start: date = TODAY):
    cat = await _setup_catalog(client, db_session)
    _, quote = await _make_accepted_quote(client, cat)
    created = await client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": quote["id"],
            "contract_type": "project",
            "start_date": start.isoformat(),
            "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100}],
            "amcs": [
                {"quotation_line_no": 1, "plan_id": cat["gold_plan"]["id"]},
                {"quotation_line_no": 2, "declined": True, "decline_reason": "Budget"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    sale = created.json()

    signed_doc = fake_documents.add_linked("revenue.contract", sale["id"])
    attached = await client.put(
        f"{BASE}/contracts/{sale['id']}/signed-document",
        json={"document_id": signed_doc},
        headers={"If-Match": created.headers["ETag"]},
    )
    activated = await client.post(
        f"{BASE}/contracts/{sale['id']}/activate",
        headers={"If-Match": attached.headers["ETag"]},
    )
    assert activated.status_code == 200, activated.text
    return cat, activated.json(), activated.json()["amcs"][0]


@pytest.mark.asyncio
async def test_amc_list_filters_search_and_patch_billing_rules(async_client, db_session, fake_documents):
    start = TODAY.replace(day=1)
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=start)
    amc_id = amc_sum["id"]

    # Search by amc_no, client name, plan name
    for q in (amc_sum["amc_no"], sale["client"]["name"], "Gold AMC"):
        res = await async_client.get(f"{BASE}/amcs", params={"q": q})
        assert res.status_code == 200
        assert [row["id"] for row in res.json()["data"]] == [amc_id]

    # Filter by status, plan_id, client_id, ending_within_days
    assert len((await async_client.get(f"{BASE}/amcs", params={"status": "active,expiring"})).json()["data"]) == 1
    assert len((await async_client.get(f"{BASE}/amcs", params={"plan_id": cat["gold_plan"]["id"]})).json()["data"]) == 1
    assert len((await async_client.get(f"{BASE}/amcs", params={"client_id": sale["client"]["id"]})).json()["data"]) == 1
    assert (await async_client.get(f"{BASE}/amcs", params={"ending_within_days": 30})).json()["data"] == []
    assert len((await async_client.get(f"{BASE}/amcs", params={"ending_within_days": 366})).json()["data"]) == 1

    # Declines list
    declines = (await async_client.get(f"{BASE}/amc-declines", params={"converted": "false"})).json()["data"]
    assert len(declines) == 1
    assert declines[0]["reason"] == "Budget"
    assert declines[0]["sale_contract_no"] == sale["contract_no"]

    # Detail read
    detail = await async_client.get(f"{BASE}/amcs/{amc_id}")
    assert detail.status_code == 200
    assert detail.headers["ETag"] == '"2"'
    assert detail.json()["sale_contract_no"] == sale["contract_no"]

    # PATCH price & start_date before invoicing -> updates AMC, AMC contract, term, payment term
    new_owner = str(uuid.uuid4())
    new_start = start + timedelta(days=5)
    patched = await async_client.patch(
        f"{BASE}/amcs/{amc_id}",
        headers={"If-Match": detail.headers["ETag"]},
        json={
            "owner_user_id": new_owner,
            "attributes": {"region": "South"},
            "start_date": new_start.isoformat(),
            "price": {"amount": 8000, "currency": "INR"},
        },
    )
    assert patched.status_code == 200, patched.text
    p_body = patched.json()
    assert p_body["owner_user_id"] == new_owner
    assert p_body["attributes"] == {"region": "South"}
    assert p_body["price"]["amount"] == "8000.00"
    assert p_body["start_date"] == new_start.isoformat()
    assert p_body["version"] == 3

    amc_contract = (await async_client.get(f"{BASE}/contracts/{p_body['amc_contract_id']}")).json()
    assert amc_contract["start_date"] == new_start.isoformat()
    assert amc_contract["total_value"]["amount"] == "8000.00"
    assert amc_contract["payment_terms"][0]["amount"]["amount"] == "2000.00"  # 8000 / 4 quarters
    ct = (
        await db_session.execute(
            select(ContractTerm).where(ContractTerm.contract_id == uuid.UUID(p_body["amc_contract_id"]))
        )
    ).scalar_one()
    assert float(ct.unit_price) == 8000.0

    # Invoice one line -> price/start_date changes are now refused (409 AMC_ALREADY_BILLED), owner still allowed
    [sched] = (
        await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": p_body["amc_contract_id"]})
    ).json()
    inv = await async_client.post(
        f"{BASE}/billing-schedules/{sched['id']}/lines/{sched['lines'][0]['id']}/invoices",
        headers=key(),
    )
    assert inv.status_code == 201, inv.text

    blocked = await async_client.patch(
        f"{BASE}/amcs/{amc_id}",
        headers={"If-Match": patched.headers["ETag"]},
        json={"price": {"amount": 9000, "currency": "INR"}},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "AMC_ALREADY_BILLED"

    owner_only = await async_client.patch(
        f"{BASE}/amcs/{amc_id}",
        headers={"If-Match": patched.headers["ETag"]},
        json={"attributes": {"region": "West"}},
    )
    assert owner_only.status_code == 200
    assert owner_only.json()["attributes"] == {"region": "West"}


@pytest.mark.asyncio
async def test_covered_items_crud_and_duplicate_device_guard(async_client, db_session, fake_documents):
    cat, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents)
    amc_id = amc_sum["id"]

    # Second AMC on line 2 (Add AMC later)
    second = (
        await async_client.post(
            f"{BASE}/contracts/{sale['id']}/amcs",
            json={"quotation_line_no": 2, "plan_id": cat["site_plan"]["id"]},
        )
    ).json()
    second_id = second["id"]

    # Declines list with converted=false is now empty, converted=true has 1
    assert (await async_client.get(f"{BASE}/amc-declines", params={"converted": "false"})).json()["data"] == []
    assert len((await async_client.get(f"{BASE}/amc-declines", params={"converted": "true"})).json()["data"]) == 1

    items = (await async_client.get(f"{BASE}/amcs/{amc_id}/items")).json()
    assert len(items) == 4
    first_item = items[0]

    # Match placeholder to an Inventory device
    device_id = str(uuid.uuid4())
    matched = await async_client.patch(
        f"{BASE}/amcs/{amc_id}/items/{first_item['id']}",
        json={
            "kind": "device",
            "inventory_device_id": device_id,
            "serial_no": "SN-001",
            "model": "Hikvision DS-2CD",
            "location": "Gate 1",
        },
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["inventory_device_id"] == device_id
    assert matched.json()["kind"] == "device"

    # Adding the same device to the second active AMC is refused -> 409 AMC_DEVICE_ALREADY_COVERED
    dup_dev = await async_client.post(
        f"{BASE}/amcs/{second_id}/items",
        json={"kind": "device", "inventory_device_id": device_id, "name": "Gate 1 Cam"},
    )
    assert dup_dev.status_code == 409
    assert dup_dev.json()["detail"]["code"] == "AMC_DEVICE_ALREADY_COVERED"
    assert dup_dev.json()["detail"]["meta"]["amc_no"] == amc_sum["amc_no"]

    # Remove the item from first AMC -> keeps history when include_removed=true, frees device for second AMC
    deleted = await async_client.delete(f"{BASE}/amcs/{amc_id}/items/{first_item['id']}")
    assert deleted.status_code == 204
    assert len((await async_client.get(f"{BASE}/amcs/{amc_id}/items")).json()) == 3
    with_removed = (
        await async_client.get(f"{BASE}/amcs/{amc_id}/items", params={"include_removed": "true"})
    ).json()
    assert len(with_removed) == 4
    assert any(i["id"] == first_item["id"] and i["removed_on"] is not None for i in with_removed)

    now_ok = await async_client.post(
        f"{BASE}/amcs/{second_id}/items",
        json={"kind": "device", "inventory_device_id": device_id, "name": "Gate 1 Cam"},
    )
    assert now_ok.status_code == 201


@pytest.mark.asyncio
async def test_amcs_tenant_isolation_and_permissions(async_client, db_session, fake_documents):
    _, _, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents)
    amc_id = amc_sum["id"]

    # Tenant isolation
    assert (
        await async_client.get(f"{BASE}/amcs/{amc_id}", headers={"X-Organization-Id": str(OTHER_ORG_ID)})
    ).status_code == 404
    assert (
        await async_client.get(f"{BASE}/amcs", headers={"X-Organization-Id": str(OTHER_ORG_ID)})
    ).json()["data"] == []

    # Permission guards
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            def as_user(*codes: str) -> httpx.AsyncClient:
                acting["actor"] = Actor(
                    user_id=TEST_USER_ID,
                    organization_id=TEST_ORG_ID,
                    user_type="employee",
                    name="User",
                    permissions=frozenset(codes),
                )
                return http

            unrelated = as_user(permissions.CLIENT_READ)
            assert (await unrelated.get(f"{BASE}/amcs")).status_code == 403
            assert (await unrelated.get(f"{BASE}/amc-declines")).status_code == 403

            reader = as_user(permissions.AMC_READ)
            assert (await reader.get(f"{BASE}/amcs")).status_code == 200
            assert (await reader.get(f"{BASE}/amcs/{amc_id}")).status_code == 200
            assert (await reader.get(f"{BASE}/amcs/{amc_id}/items")).status_code == 200
            assert (await reader.get(f"{BASE}/amc-declines")).status_code == 200
            assert (
                await reader.post(f"{BASE}/amcs/{amc_id}/items", json={"kind": "item", "name": "X"})
            ).status_code == 403
            assert (
                await reader.patch(f"{BASE}/amcs/{amc_id}", headers={"If-Match": '"1"'}, json={"attributes": {}})
            ).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_list_declines_cursor_paging_matches_sort_order(async_client, db_session, fake_documents):
    cat, sale, _ = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    client_id = uuid.UUID(sale["client"]["id"])
    offering_id = uuid.UUID(cat["cctv_off"]["id"])
    contract_id = uuid.UUID(sale["id"])

    # Assign UUIDs specifically so newest row has largest UUID and older rows have smaller UUIDs,
    # plus two rows sharing the same declined_on date to verify composite (declined_on desc, id asc).
    id_newest = uuid.UUID("ffffffff-0000-4000-8000-000000000001")
    id_mid_a = uuid.UUID("11111111-0000-4000-8000-000000000001")
    id_mid_b = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
    id_oldest = uuid.UUID("00000001-0000-4000-8000-000000000001")

    db_session.add_all(
        [
            AmcDecline(
                id=id_oldest,
                organization_id=TEST_ORG_ID,
                client_id=client_id,
                sale_contract_id=contract_id,
                quotation_line_no=1,
                offering_id=offering_id,
                declined_on=TODAY - timedelta(days=2),
            ),
            AmcDecline(
                id=id_mid_b,
                organization_id=TEST_ORG_ID,
                client_id=client_id,
                sale_contract_id=contract_id,
                quotation_line_no=1,
                offering_id=offering_id,
                declined_on=TODAY - timedelta(days=1),
            ),
            AmcDecline(
                id=id_mid_a,
                organization_id=TEST_ORG_ID,
                client_id=client_id,
                sale_contract_id=contract_id,
                quotation_line_no=1,
                offering_id=offering_id,
                declined_on=TODAY - timedelta(days=1),
            ),
            AmcDecline(
                id=id_newest,
                organization_id=TEST_ORG_ID,
                client_id=client_id,
                sale_contract_id=contract_id,
                quotation_line_no=1,
                offering_id=offering_id,
                declined_on=TODAY,
            ),
        ]
    )
    await db_session.commit()

    collected: list[str] = []
    cursor = None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = (await async_client.get(f"{BASE}/amc-declines", params=params)).json()
        collected.extend(row["id"] for row in page["data"])
        if not page["page"]["has_more"]:
            break
        cursor = page["page"]["next_cursor"]

    expected = [str(id_newest), str(id_mid_a), str(id_mid_b), str(id_oldest)]
    assert [row_id for row_id in collected if row_id in expected] == expected
    assert len(collected) == len(set(collected))


@pytest.mark.asyncio
async def test_correct_contract_refuses_amc_contracts(async_client, db_session, fake_documents):
    _, _, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    amc_contract_id = amc_sum["amc_contract_id"]
    contract = (await async_client.get(f"{BASE}/contracts/{amc_contract_id}")).json()

    res = await async_client.patch(
        f"{BASE}/contracts/{amc_contract_id}",
        headers={"If-Match": f'"{contract["version"]}"'},
        json={"start_date": (TODAY + timedelta(days=3)).isoformat()},
    )
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "AMC_CONTRACT_MANAGED_ON_AMC"
    assert res.json()["detail"]["message"] == "Change it on the AMC page."


@pytest.mark.asyncio
async def test_cancel_amc_contract_cancels_its_amc(async_client, db_session, fake_documents):
    """S2: correcting an AMC contract is refused, but a mistaken AMC can still be cancelled from its contract."""
    _, sale, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    amc_contract = (await async_client.get(f"{BASE}/contracts/{amc_sum['amc_contract_id']}")).json()

    res = await async_client.post(
        f"{BASE}/contracts/{amc_contract['id']}/cancel",
        headers={"If-Match": f'"{amc_contract["version"]}"'},
        json={"reason": "AMC chosen by mistake"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelled"
    assert (await async_client.get(f"{BASE}/amcs/{amc_sum['id']}")).json()["status"] == "cancelled"
    # The sale itself is untouched.
    assert (await async_client.get(f"{BASE}/contracts/{sale['id']}")).json()["status"] == sale["status"]


@pytest.mark.asyncio
async def test_cancelling_a_renewal_reopens_the_amc_it_renewed(async_client, db_session, fake_documents):
    """S2: a renewal cancelled by mistake hands the renewal back, so the old AMC can be renewed again."""
    from models.amc import Amc
    from models.renewal import Renewal

    _, _, amc_sum = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    old_id = uuid.UUID(amc_sum["id"])
    old_amc = await db_session.get(Amc, old_id)
    old_amc.status = "expiring"
    db_session.add(
        Renewal(contract_id=old_amc.amc_contract_id, date=old_amc.end_date, status="pending", owner_user_id=TEST_USER_ID)
    )
    await db_session.commit()

    renewed = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert renewed.status_code in (200, 201), renewed.text
    new_amc = renewed.json()
    new_contract = (await async_client.get(f"{BASE}/contracts/{new_amc['amc_contract_id']}")).json()

    res = await async_client.post(
        f"{BASE}/contracts/{new_contract['id']}/cancel",
        headers={"If-Match": f'"{new_contract["version"]}"'},
        json={"reason": "Renewed by mistake"},
    )
    assert res.status_code == 200, res.text

    assert (await async_client.get(f"{BASE}/amcs/{new_amc['id']}")).json()["status"] == "cancelled"
    old_after = (await async_client.get(f"{BASE}/amcs/{old_id}")).json()
    assert old_after["status"] == "expiring"
    assert old_after["renewed_by_amc_id"] is None
    renewal = (
        await db_session.execute(select(Renewal).where(Renewal.contract_id == old_amc.amc_contract_id))
    ).scalars().one()
    await db_session.refresh(renewal)
    assert renewal.status == "pending"

    again = await async_client.post(f"{BASE}/amcs/{old_id}/renew", json={})
    assert again.status_code in (200, 201), again.text


@pytest.mark.asyncio
async def test_contract_update_rejects_removed_amcs_field(async_client, db_session, fake_documents):
    _, sale, _ = await _onboard_with_amc(async_client, db_session, fake_documents, start=TODAY)
    res = await async_client.patch(
        f"{BASE}/contracts/{sale['id']}",
        headers={"If-Match": f'"{sale["version"]}"'},
        json={"amcs": []},
    )
    assert res.status_code == 422
