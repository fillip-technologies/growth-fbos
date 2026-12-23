"""Tests for service categories and service providers kept in Revenue (client services moved to Money in step 5.6)."""
import uuid

import httpx
import pytest

from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def _upsert_provider(async_client: httpx.AsyncClient, name: str, *, org_id=TEST_ORG_ID, **extra) -> httpx.Response:
    return await async_client.post(
        f"{BASE}/internal/service-providers",
        json={"id": str(uuid.uuid4()), "organization_id": str(org_id), "name": name, "version": 1, **extra},
    )


async def test_categories_defaults_and_custom(async_client: httpx.AsyncClient):
    res = await async_client.get(f"{BASE}/service-categories")
    assert res.status_code == 200
    names = {c["name"] for c in res.json()["data"]}
    assert {"Hosting", "Insurance", "Logistics"} <= names

    # Listing again must not duplicate the defaults
    again = await async_client.get(f"{BASE}/service-categories")
    assert len(again.json()["data"]) == len(names)

    created = await async_client.post(f"{BASE}/service-categories", json={"name": "Security Guards"})
    assert created.status_code == 201

    dup = await async_client.post(f"{BASE}/service-categories", json={"name": "security guards"})
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "DUPLICATE_NAME"


async def test_service_providers_read_and_internal_upsert(async_client: httpx.AsyncClient):
    res = await _upsert_provider(async_client, "Hostinger", contact_name="Support")
    assert res.status_code == 200, res.text
    provider_id = res.json()["id"]

    listed = await async_client.get(f"{BASE}/service-providers", params={"q": "host"})
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()["data"]] == [provider_id]

    got = await async_client.get(f"{BASE}/service-providers/{provider_id}")
    assert got.status_code == 200
    assert got.json()["name"] == "Hostinger"
    assert got.headers["ETag"] == '"1"'
