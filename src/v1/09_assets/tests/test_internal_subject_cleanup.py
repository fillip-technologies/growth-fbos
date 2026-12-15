"""Tests for Assets internal subject impact & cleanup endpoints (DEL-5)."""

from datetime import date
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.asset import Asset, AssetType, Credential, MaintenanceRecord
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/assets/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def test_unlinks_maintenance_and_credentials_with_org_isolation(async_client, db_session: AsyncSession):
    task_id = uuid.uuid4()
    client_id = uuid.uuid4()
    wu_id = uuid.uuid4()

    atype = (await db_session.execute(select(AssetType).limit(1))).scalar_one()
    asset_t = Asset(organization_id=TEST_ORG_ID, asset_type_id=atype.id, asset_tag="AT-1", name="Laptop 1")
    asset_other = Asset(organization_id=OTHER_ORG_ID, asset_type_id=atype.id, asset_tag="AT-2", name="Laptop 2")
    db_session.add_all([asset_t, asset_other])
    await db_session.flush()

    m_target = MaintenanceRecord(
        asset_id=asset_t.id, maintenance_type="preventive", scheduled_on=date(2026, 2, 1), task_id=task_id
    )
    m_other = MaintenanceRecord(
        asset_id=asset_other.id, maintenance_type="preventive", scheduled_on=date(2026, 2, 1), task_id=task_id
    )
    cred_client = Credential(organization_id=TEST_ORG_ID, name="Client VPN", kind="vpn", client_id=client_id)
    cred_wu = Credential(organization_id=TEST_ORG_ID, name="Proj Key", kind="api_key", work_unit_id=wu_id)
    cred_other = Credential(
        organization_id=OTHER_ORG_ID, name="Other", kind="vpn", client_id=client_id, work_unit_id=wu_id
    )
    db_session.add_all([m_target, m_other, cred_client, cred_wu, cred_other])
    await db_session.commit()

    imp_t = (await async_client.get(f"{BASE}/delivery.task/{task_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert imp_t == {"deletes": [], "unlinks": [{"kind": "maintenance_records", "label": "Maintenance records", "count": 1}]}

    imp_c = (await async_client.get(f"{BASE}/client/{client_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert imp_c == {"deletes": [], "unlinks": [{"kind": "credentials", "label": "Credentials", "count": 1}]}

    imp_w = (await async_client.get(f"{BASE}/work_unit/{wu_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert imp_w == {"deletes": [], "unlinks": [{"kind": "credentials", "label": "Credentials", "count": 1}]}

    assert (await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/revenue.client/{client_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/project/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    # Idempotent
    assert (await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204

    for obj in (m_target, m_other, cred_client, cred_wu, cred_other):
        await db_session.refresh(obj)

    assert m_target.task_id is None
    assert m_other.task_id == task_id
    assert cred_client.client_id is None
    assert cred_wu.work_unit_id is None
    assert cred_other.client_id == client_id
    assert cred_other.work_unit_id == wu_id


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "assets-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/task/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/task/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "assets-secret"},
    )
    assert r_ok.status_code == 200
