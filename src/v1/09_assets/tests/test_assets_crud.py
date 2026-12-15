import uuid
from datetime import date
import httpx
import pytest

from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio
BASE = "/v1"


def if_match(record: dict) -> dict:
    return {"If-Match": f'"{record["version"]}"'}


async def ok(response: httpx.Response, status: int = 200) -> dict:
    assert response.status_code == status, f"Expected {status}, got {response.status_code}: {response.text}"
    return response.json()


async def test_register_asset_and_tag_generation(async_client: httpx.AsyncClient):
    """Test asset registration with atomic sequence tag generation."""
    owning_unit_id = uuid.uuid4()
    branch_id = uuid.uuid4()

    asset_data = {
        "name": 'MacBook Pro 16" M3 Max',
        "type_code": "laptop",
        "owner_unit_id": str(owning_unit_id),
        "location_branch_id": str(branch_id),
        "location_details": "Patna Office - 2nd Floor Dev Bay",
        "criticality": "high",
        "serial_no": "C02XYZ123456",
        "acquisition_cost": {"amount": 249000.0, "currency": "INR"},
        "attributes": {"ram_gb": 36, "storage_gb": 1000},
    }

    res = await ok(await async_client.post(f"{BASE}/assets", json=asset_data), 201)
    assert res["name"] == 'MacBook Pro 16" M3 Max'
    assert res["status"] == "in_stock"
    assert res["version"] == 1
    assert res["asset_tag"].startswith("LAP-")
    assert res["location_branch_id"] == str(branch_id)
    assert res["location_details"] == "Patna Office - 2nd Floor Dev Bay"
    assert res["acquisition_cost"]["amount"] == "249000.00"

    # Second asset gets next incremented sequence number
    res2 = await ok(await async_client.post(f"{BASE}/assets", json=asset_data), 201)
    assert res2["asset_tag"] != res["asset_tag"]


async def test_update_asset_concurrency(async_client: httpx.AsyncClient):
    """Test optimistic locking with ETag and If-Match on asset updates."""
    asset_data = {
        "name": 'Dell UltraSharp 27" 4K',
        "type_code": "monitor",
        "owner_unit_id": str(uuid.uuid4()),
    }
    asset = await ok(await async_client.post(f"{BASE}/assets", json=asset_data), 201)
    asset_id = asset["id"]

    # Update without If-Match should fail with 428
    no_etag_res = await async_client.patch(
        f"{BASE}/assets/{asset_id}",
        json={"name": 'Dell UltraSharp 27" USB-C Hub'},
    )
    assert no_etag_res.status_code == 428

    # Update with wrong version should fail with 412
    wrong_etag_res = await async_client.patch(
        f"{BASE}/assets/{asset_id}",
        headers={"If-Match": '"999"'},
        json={"name": 'Dell UltraSharp 27" USB-C Hub'},
    )
    assert wrong_etag_res.status_code == 412

    # Update with valid If-Match should succeed and increment version
    updated = await ok(
        await async_client.patch(
            f"{BASE}/assets/{asset_id}",
            headers=if_match(asset),
            json={"name": 'Dell UltraSharp 27" USB-C Hub'},
        ),
        200,
    )
    assert updated["name"] == 'Dell UltraSharp 27" USB-C Hub'
    assert updated["version"] == 2


async def test_the_asset_list_pages_by_number(async_client):
    for n in range(3):
        res = await async_client.post(
            "/v1/assets", json={"name": f"Laptop {n}", "type_code": "network_equipment", "owner_unit_id": str(uuid.uuid4())}
        )
        assert res.status_code == 201, res.text

    everything = (await async_client.get("/v1/assets", params={"limit": 100})).json()
    first = (await async_client.get("/v1/assets", params={"limit": 2, "page": 1})).json()
    second = (await async_client.get("/v1/assets", params={"limit": 2, "page": 2})).json()

    assert [a["id"] for a in first["data"] + second["data"]] == [a["id"] for a in everything["data"]]
    assert (first["page"]["total"], first["page"]["page"], first["page"]["has_more"]) == (3, 1, True)
    assert (second["page"]["total"], second["page"]["has_more"]) == (3, False)
    assert everything["page"]["total"] is None


async def test_the_asset_list_searches_tag_name_and_serial(async_client):
    made = []
    for name, serial in (("Dell Latitude", "SN-DL-1"), ("HP Printer", "SN-HP-9")):
        res = await async_client.post(
            "/v1/assets", json={"name": name, "type_code": "laptop", "serial_no": serial, "owner_unit_id": str(uuid.uuid4())}
        )
        assert res.status_code == 201, res.text
        made.append(res.json())

    async def names(q):
        res = await async_client.get("/v1/assets", params={"q": q, "page": 1})
        assert res.status_code == 200, res.text
        return [a["name"] for a in res.json()["data"]]

    assert await names("latitude") == ["Dell Latitude"]
    assert await names("sn-hp") == ["HP Printer"]
    assert await names(made[0]["asset_tag"].lower()) == ["Dell Latitude"]
    assert len(await names("d")) == 2  # under 2 characters narrows nothing
    assert await names("%%") == []
