"""Tests for Step 3 HTTP clients: Identity `with_units=true`, DeliveryClient, and RevenueClient."""

import uuid

import httpx
import pytest

from exceptions import VaultLookupUnavailableError
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient
from services.revenue_client import RevenueClient

pytestmark = pytest.mark.asyncio


async def test_identity_resolve_actor_sends_with_units_true():
    captured_requests: list[httpx.Request] = []
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    unit_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "user_id": str(user_id),
                "organization_id": str(org_id),
                "user_type": "employee",
                "name": "Asha",
                "is_superuser": False,
                "permissions": ["assets.vault.read"],
                "own_records_only": [],
                "unit_scopes": {},
                "member_unit_ids": [str(unit_id)],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://identity.test") as http:
        client = IdentityClient(http, internal_token="tok-123")
        actor = await client.resolve_actor("Bearer abc", org_id)

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.url.params.get("with_units") == "true"
    assert req.headers.get("X-Organization-Id") == str(org_id)
    assert req.headers.get("X-FBOS-Internal-Token") == "tok-123"
    assert actor.member_unit_ids == frozenset({unit_id})


async def test_delivery_client_refs_and_memberships_and_unavailable():
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    wu_id = uuid.uuid4()
    client_id = uuid.uuid4()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-FBOS-Internal-Token") == "tok"
        if request.url.path == "/api/delivery/v1/internal/work-units/refs":
            return httpx.Response(
                200,
                json={"data": [{"id": str(wu_id), "name": "Portal Build", "client_id": str(client_id)}]},
            )
        if request.url.path == "/api/delivery/v1/internal/work-unit-memberships":
            return httpx.Response(200, json={"data": [str(wu_id)]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler), base_url="http://delivery.test") as http:
        client = DeliveryClient(http, internal_token="tok")
        ref = await client.work_unit_ref(org_id, wu_id)
        assert ref is not None and ref.name == "Portal Build" and ref.client_id == client_id
        memberships = await client.work_unit_memberships(org_id, user_id)
        assert memberships == frozenset({wu_id})

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler), base_url="http://delivery.test") as http:
        down_client = DeliveryClient(http, internal_token="tok")
        with pytest.raises(VaultLookupUnavailableError) as exc_refs:
            await down_client.work_unit_refs(org_id, [wu_id])
        assert exc_refs.value.status_code == 503
        assert exc_refs.value.detail["code"] == "VAULT_LOOKUP_UNAVAILABLE"

        with pytest.raises(VaultLookupUnavailableError) as exc_mem:
            await down_client.work_unit_memberships(org_id, user_id)
        assert exc_mem.value.status_code == 503
        assert exc_mem.value.detail["code"] == "VAULT_LOOKUP_UNAVAILABLE"


async def test_revenue_client_refs_and_unavailable():
    org_id = uuid.uuid4()
    cust_id = uuid.uuid4()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-FBOS-Internal-Token") == "tok"
        return httpx.Response(
            200,
            json={"data": [{"id": str(cust_id), "code": "ACME", "name": "Acme", "status": "active"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler), base_url="http://revenue.test") as http:
        client = RevenueClient(http, internal_token="tok")
        ref = await client.client_ref(org_id, cust_id)
        assert ref is not None and ref.code == "ACME" and ref.name == "Acme" and ref.status == "active"

    def bad_status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": "bad gateway"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_status_handler), base_url="http://revenue.test") as http:
        down_client = RevenueClient(http, internal_token="tok")
        with pytest.raises(VaultLookupUnavailableError) as exc_info:
            await down_client.client_ref(org_id, cust_id)
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["code"] == "VAULT_LOOKUP_UNAVAILABLE"
