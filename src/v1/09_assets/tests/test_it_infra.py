from datetime import date, timedelta
from pathlib import Path
import uuid

import httpx
import pytest

from dependencies import get_actor
from main import app
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/assets/v1"


async def _ok(res: httpx.Response, expected_status: int = 200) -> dict:
    assert res.status_code == expected_status, f"Expected {expected_status}, got {res.status_code}: {res.text}"
    return res.json()


async def test_infra_resource_lifecycle_alerts_renew_and_summary(async_client: httpx.AsyncClient):
    today = date.today()
    expiring = today + timedelta(days=10)
    expired = today - timedelta(days=2)
    healthy = today + timedelta(days=180)

    # Create vendor (internal upsert) + vendor account to verify cross-table FK check
    vendor = await _ok(
        await async_client.post(
            f"{BASE}/internal/vendors",
            json={
                "id": str(uuid.uuid4()),
                "organization_id": str(TEST_ORG_ID),
                "code": "VND-CF",
                "name": "Cloudflare",
                "vendor_type": "cloud",
                "status": "active",
            },
        ),
        200,
    )
    account = await _ok(
        await async_client.post(
            f"{BASE}/vendor-accounts",
            json={"vendor_id": vendor["id"], "account_identifier": "infra@fbos.example.com"},
        ),
        201,
    )

    domain = await _ok(
        await async_client.post(
            f"{BASE}/infra/resources",
            json={
                "name": "Primary Domain fillip.io",
                "resource_type": "domain",
                "environment": "production",
                "hostname_or_domain": "fillip.io",
                "registrar_or_issuer": "Cloudflare",
                "vendor_account_id": account["id"],
                "expires_at": expiring.isoformat(),
                "renewal_notice_days": 30,
                "auto_renew": False,
            },
        ),
        201,
    )
    assert domain["code"] == "INF-0001"
    assert domain["status"] == "expiring_soon"
    assert domain["days_until_expiry"] == 10

    ssl = await _ok(
        await async_client.post(
            f"{BASE}/infra/resources",
            json={
                "name": "API Wildcard SSL",
                "resource_type": "ssl_certificate",
                "environment": "production",
                "hostname_or_domain": "*.api.fillip.io",
                "registrar_or_issuer": "Let's Encrypt",
                "expires_at": expired.isoformat(),
            },
        ),
        201,
    )
    assert ssl["code"] == "INF-0002"
    assert ssl["status"] == "expired"

    server = await _ok(
        await async_client.post(
            f"{BASE}/infra/resources",
            json={
                "name": "App Cluster Node 1",
                "resource_type": "server",
                "environment": "production",
                "ip_address": "10.10.2.15",
                "region": "ap-south-1",
                "expires_at": healthy.isoformat(),
            },
        ),
        201,
    )
    assert server["status"] == "active"

    # Asset with expiry should also appear in expiry alerts
    asset_expiring = await _ok(
        await async_client.post(
            f"{BASE}/assets",
            json={
                "name": "Production Domain Backup",
                "type_code": "saas_subscription",
                "owner_unit_id": str(uuid.uuid4()),
                "expires_at": (today + timedelta(days=5)).isoformat(),
            },
        ),
        201,
    )
    assert asset_expiring["id"]

    # Alerts within 30 days should return SSL (-2 days), Asset (+5 days), Domain (+10 days), in order
    alerts = (await async_client.get(f"{BASE}/infra/alerts?within_days=30")).json()
    assert len(alerts) == 3
    assert [a["source"] for a in alerts] == ["infra", "asset", "infra"]
    assert alerts[0]["severity"] == "expired"
    assert alerts[1]["severity"] == "critical"
    assert alerts[2]["severity"] == "warning"

    # Renew SSL certificate for 1 year
    renewed = await _ok(
        await async_client.post(
            f"{BASE}/infra/resources/{ssl['id']}/renew",
            json={"expires_at": (today + timedelta(days=365)).isoformat(), "auto_renew": True, "notes": "Renewed cert"},
        )
    )
    assert renewed["status"] == "active"
    assert renewed["auto_renew"] is True

    # Filter list by expiring_soon -> only domain remains
    listed = await _ok(await async_client.get(f"{BASE}/infra/resources?status=expiring_soon"))
    assert len(listed["data"]) == 1
    assert listed["data"][0]["id"] == domain["id"]

    # Summary check
    summary = await _ok(await async_client.get(f"{BASE}/infra/summary"))
    assert summary["resources_total"] == 3
    assert summary["active"] == 2
    assert summary["expiring_soon"] == 1
    assert summary["expired"] == 0


async def test_it_helpdesk_ticket_flow_and_tenant_isolation(async_client: httpx.AsyncClient):
    infra = await _ok(
        await async_client.post(
            f"{BASE}/infra/resources",
            json={"name": "Office VPN Host", "resource_type": "hosting"},
        ),
        201,
    )
    asset = await _ok(
        await async_client.post(
            f"{BASE}/assets",
            json={
                "name": "ThinkPad X1",
                "type_code": "laptop",
                "owner_unit_id": str(uuid.uuid4()),
            },
        ),
        201,
    )

    ticket = await _ok(
        await async_client.post(
            f"{BASE}/it-tickets",
            json={
                "title": "VPN disconnects every 5 minutes",
                "description": "Happens on Office VPN Host from ThinkPad",
                "category": "network",
                "priority": "critical",
                "asset_id": asset["id"],
                "infra_resource_id": infra["id"],
            },
        ),
        201,
    )
    assert ticket["status"] == "open"
    assert ticket["ticket_no"].startswith("IT-")
    assert ticket["requester_user_id"] == str(TEST_USER_ID)

    assignee = uuid.uuid4()
    assigned = await _ok(
        await async_client.post(
            f"{BASE}/it-tickets/{ticket['id']}/assign",
            json={"assignee_user_id": str(assignee)},
        )
    )
    assert assigned["status"] == "in_progress"
    assert assigned["assignee_user_id"] == str(assignee)

    resolved = await _ok(
        await async_client.post(
            f"{BASE}/it-tickets/{ticket['id']}/resolve",
            json={"resolution_notes": "Rotated WireGuard peer key"},
        )
    )
    assert resolved["status"] == "resolved"
    assert resolved["resolved_at"] is not None

    # Cannot re-assign a resolved ticket -> 409
    bad_assign = await async_client.post(
        f"{BASE}/it-tickets/{ticket['id']}/assign",
        json={"assignee_user_id": str(uuid.uuid4())},
    )
    assert bad_assign.status_code == 409

    closed = await _ok(await async_client.post(f"{BASE}/it-tickets/{ticket['id']}/close"))
    assert closed["status"] == "closed"
    assert closed["closed_at"] is not None

    # Summary reflects closed critical ticket
    summary = await _ok(await async_client.get(f"{BASE}/infra/summary"))
    assert summary["tickets_total"] == 1
    assert summary["tickets_closed"] == 1
    assert summary["tickets_critical_open"] == 0

    # Other organization cannot see this ticket -> 404
    other_org = uuid.uuid4()
    cross = await async_client.get(
        f"{BASE}/it-tickets/{ticket['id']}",
        headers={"X-Organization-Id": str(other_org)},
    )
    assert cross.status_code == 404


async def test_infra_permissions_enforced(async_client: httpx.AsyncClient):
    # Member with INFRA_READ + INFRA_REQUEST can view and file IT tickets, but cannot manage infra or close tickets
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Member User",
        is_superuser=False,
        permissions=frozenset([permissions.INFRA_READ, permissions.INFRA_REQUEST]),
    )
    assert (await async_client.get(f"{BASE}/infra/resources")).status_code == 200
    assert (await async_client.get(f"{BASE}/infra/alerts")).status_code == 200

    ticket = await _ok(
        await async_client.post(
            f"{BASE}/it-tickets",
            json={"title": "Need monitor cable", "category": "hardware"},
        ),
        201,
    )
    # Member cannot create infra resource or assign/resolve IT ticket
    forbidden_res = await async_client.post(
        f"{BASE}/infra/resources",
        json={"name": "Unauthorized server", "resource_type": "server"},
    )
    assert forbidden_res.status_code == 403
    assert (
        await async_client.post(
            f"{BASE}/it-tickets/{ticket['id']}/resolve",
            json={"resolution_notes": "nope"},
        )
    ).status_code == 403


async def test_infra_codes_in_identity_catalog():
    catalog = (Path(__file__).resolve().parents[2] / "01_identity" / "services" / "permission_catalog.py").read_text(
        encoding="utf-8"
    )
    for code in (permissions.INFRA_READ, permissions.INFRA_REQUEST, permissions.INFRA_WRITE):
        assert f'"{code}"' in catalog
