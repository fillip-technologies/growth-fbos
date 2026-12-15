"""Tests for Revenue internal subject impact & cleanup endpoints (DEL-5)."""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.activity import Activity
from models.campaign import AdCampaign
from models.invoice import Invoice
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def test_unlinks_invoices_campaigns_and_activities_keeping_records(async_client, db_session: AsyncSession):
    wu_id = uuid.uuid4()
    task_id = uuid.uuid4()
    client_id = uuid.uuid4()

    inv = Invoice(
        organization_id=TEST_ORG_ID,
        doc_type="invoice",
        client_id=client_id,
        work_unit_id=wu_id,
        supplier_gstin="29ABCDE1234F1Z5",
        place_of_supply="29",
    )
    inv_other = Invoice(
        organization_id=OTHER_ORG_ID,
        doc_type="invoice",
        client_id=client_id,
        work_unit_id=wu_id,
        supplier_gstin="29ABCDE1234F1Z5",
        place_of_supply="29",
    )
    camp = AdCampaign(
        organization_id=TEST_ORG_ID,
        campaign_no="CMP-1",
        name="Search Q1",
        platform="google",
        project_id=wu_id,
    )
    act = Activity(
        organization_id=TEST_ORG_ID,
        subject_type="revenue.client",
        subject_id=client_id,
        activity_type="task_done",
        owner_user_id=TEST_USER_ID,
        source_type="delivery.task",
        source_id=task_id,
    )
    db_session.add_all([inv, inv_other, camp, act])
    await db_session.commit()

    wu_imp = (
        await async_client.get(f"{BASE}/delivery.work_unit/{wu_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    ).json()
    assert wu_imp["deletes"] == []
    assert {r["kind"]: r["count"] for r in wu_imp["unlinks"]} == {"invoices": 1, "campaigns": 1}

    t_imp = (
        await async_client.get(f"{BASE}/task/{task_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    ).json()
    assert t_imp == {"deletes": [], "unlinks": [{"kind": "activities", "label": "Customer timeline activities", "count": 1}]}

    assert (await async_client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204

    await db_session.refresh(inv)
    await db_session.refresh(inv_other)
    await db_session.refresh(camp)
    await db_session.refresh(act)

    assert inv.work_unit_id is None
    assert inv_other.work_unit_id == wu_id
    assert camp.project_id is None
    assert act.source_type is None
    assert act.source_id is None


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "rev-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/work_unit/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/work_unit/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "rev-secret"},
    )
    assert r_ok.status_code == 200
