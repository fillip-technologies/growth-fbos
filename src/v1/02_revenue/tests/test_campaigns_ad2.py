"""Tests for AD-2: Ad campaigns CRUD, daily results, calculated CPL/ROAS metrics, filters, permissions & tenant isolation."""

from datetime import date
from decimal import Decimal
import uuid

import pytest

from dependencies import get_actor
from main import app
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from permissions import CAMPAIGN_MANAGE, CAMPAIGN_READ
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def test_campaigns_crud_daily_metrics_filters_and_roi_totals(async_client, db_session):
    client = Client(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="CL-ADS-1",
        name="Bright Dental",
        legal_name="Bright Dental Pvt Ltd",
        client_type="sme",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.commit()

    # 1. Create company campaign (google) & customer campaign (meta)
    c_comp_res = await async_client.post(
        f"{BASE}/campaigns",
        json={
            "name": "Q4 Search Lead Gen",
            "platform": "google",
            "objective": "leads",
            "for_whom": "company",
            "budget_type": "monthly",
            "budget_amount": 50000,
            "currency": "INR",
            "start_date": "2026-12-01",
            "utm_campaign": "q4_search_leads",
            "checklist": ["daily_spend_check", "weekly_optimisation"],
        },
    )
    assert c_comp_res.status_code == 201, c_comp_res.text
    c_comp = c_comp_res.json()
    assert c_comp["campaign_no"].startswith("CMP-")
    assert c_comp["status"] == "draft"
    assert c_comp["for_whom"] == "company"
    assert c_comp["totals"]["spend"] == 0.0

    c_cust_res = await async_client.post(
        f"{BASE}/campaigns",
        json={
            "name": "Bright Dental Meta Leads",
            "platform": "meta",
            "objective": "leads",
            "for_whom": "customer",
            "client_id": str(client.id),
            "budget_type": "daily",
            "budget_amount": 2000,
            "currency": "INR",
            "utm_campaign": "bright_meta",
        },
    )
    assert c_cust_res.status_code == 201, c_cust_res.text
    c_cust = c_cust_res.json()
    assert c_cust["client_name"] == "Bright Dental"

    # 2. Record daily results (same date overwrites cleanly)
    d1 = await async_client.post(
        f"{BASE}/campaigns/{c_comp['id']}/daily",
        json={
            "metric_date": "2026-12-02",
            "spend": 1200.0,
            "impressions": 4000,
            "clicks": 160,
            "leads_reported": 4,
            "conversions": 1,
        },
    )
    assert d1.status_code == 200, d1.text
    d1_upd = await async_client.post(
        f"{BASE}/campaigns/{c_comp['id']}/daily",
        json={
            "metric_date": "2026-12-02",
            "spend": 1500.0,
            "impressions": 5000,
            "clicks": 200,
            "leads_reported": 5,
            "conversions": 1,
        },
    )
    assert d1_upd.status_code == 200
    d2 = await async_client.post(
        f"{BASE}/campaigns/{c_comp['id']}/daily",
        json={
            "metric_date": "2026-12-03",
            "spend": 1500.0,
            "impressions": 5000,
            "clicks": 180,
            "leads_reported": 3,
            "conversions": 1,
        },
    )
    assert d2.status_code == 200

    daily_list = await async_client.get(
        f"{BASE}/campaigns/{c_comp['id']}/daily",
        params={"from": "2026-12-02", "to": "2026-12-03"},
    )
    assert daily_list.status_code == 200
    assert len(daily_list.json()) == 2
    assert sum(row["spend"] for row in daily_list.json()) == 3000.0

    # 3. Seed 2 CRM leads linked to c_comp (one won with INR 15000 contract -> spend=3000, CPL=1500, ROAS=5.0)
    lead_open = Lead(
        organization_id=TEST_ORG_ID,
        name="LD-ADS-1",
        contact_name="Lead Open",
        campaign_id=uuid.UUID(c_comp["id"]),
        source="campaign",
        company_ref="q4_search_leads",
        status="new",
    )
    lead_won = Lead(
        organization_id=TEST_ORG_ID,
        name="LD-ADS-2",
        contact_name="Lead Won",
        campaign_id=uuid.UUID(c_comp["id"]),
        source="campaign",
        company_ref="q4_search_leads",
        status="converted",
    )
    db_session.add_all([lead_open, lead_won])
    await db_session.flush()

    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        lead_id=lead_won.id,
        name="Won Deal from Search",
        status="won",
        expected_value=Decimal("15000"),
        currency="INR",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(opp)
    await db_session.flush()
    db_session.add(
        Contract(
            organization_id=TEST_ORG_ID,
            client_id=client.id,
            opportunity_id=opp.id,
            contract_no="CT-ADS-1",
            contract_type="retainer",
            status="active",
            start_date=date(2026, 12, 1),
            end_date=date(2027, 11, 30),
            total_value=Decimal("15000"),
            currency="INR",
        )
    )
    await db_session.commit()

    detail = (await async_client.get(f"{BASE}/campaigns/{c_comp['id']}")).json()
    totals = detail["totals"]
    assert totals["spend"] == 3000.0
    assert totals["impressions"] == 10000
    assert totals["clicks"] == 380
    assert totals["leads"] == 2
    assert totals["won_leads"] == 1
    assert totals["revenue"] == 15000.0
    assert totals["cost_per_lead"] == 1500.0
    assert totals["roas"] == 5.0

    # Campaign leads listing
    camp_leads = (await async_client.get(f"{BASE}/campaigns/{c_comp['id']}/leads")).json()
    assert len(camp_leads["data"]) == 2

    # Filters: platform, customer, q, summary
    assert len((await async_client.get(f"{BASE}/campaigns", params={"platform": "google"})).json()["data"]) == 1
    assert len((await async_client.get(f"{BASE}/campaigns", params={"customer": str(client.id)})).json()["data"]) == 1
    assert len((await async_client.get(f"{BASE}/campaigns", params={"q": "bright_meta"})).json()["data"]) == 1

    summ = (await async_client.get(f"{BASE}/campaigns/summary")).json()
    assert summ["campaign_count"] == 2
    assert summ["total_spend"] == 3000.0
    assert summ["total_leads"] == 2
    assert summ["won_leads"] == 1
    assert summ["total_revenue"] == 15000.0
    assert summ["roas"] == 5.0

    # Update + ETag concurrency check
    assert (await async_client.patch(f"{BASE}/campaigns/{c_comp['id']}", json={"name": "Missing ETag"})).status_code == 428
    assert (
        await async_client.patch(
            f"{BASE}/campaigns/{c_comp['id']}",
            json={"name": "Stale ETag"},
            headers={"If-Match": '"99"'},
        )
    ).status_code == 412
    upd = await async_client.patch(
        f"{BASE}/campaigns/{c_comp['id']}",
        json={"name": "Q4 Search Lead Gen v2"},
        headers={"If-Match": f'"{detail["version"]}"'},
    )
    assert upd.status_code == 200
    assert upd.json()["name"] == "Q4 Search Lead Gen v2"


async def test_campaigns_permissions_internal_and_tenant_isolation(async_client):
    created = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={"name": "Org A Campaign", "platform": "linkedin"},
        )
    ).json()
    cid = created["id"]

    # Second company isolation
    other_org = str(uuid.uuid4())
    assert (
        await async_client.get(f"{BASE}/campaigns", headers={"X-Organization-Id": other_org})
    ).json()["data"] == []
    assert (
        await async_client.get(f"{BASE}/campaigns/{cid}", headers={"X-Organization-Id": other_org})
    ).status_code == 404
    assert (
        await async_client.get(f"{BASE}/campaigns/{cid}/daily", headers={"X-Organization-Id": other_org})
    ).status_code == 404
    assert (
        await async_client.post(
            f"{BASE}/campaigns/{cid}/daily",
            json={"metric_date": "2026-12-05", "spend": 100},
            headers={"X-Organization-Id": other_org},
        )
    ).status_code == 404

    # Internal record owner + subject access
    owner_res = await async_client.get(
        f"{BASE}/internal/record-owner",
        params={"organization_id": str(TEST_ORG_ID), "subject_type": "revenue.ad_campaign", "subject_id": cid},
    )
    assert owner_res.status_code == 200
    assert owner_res.json()["owner_user_id"] == str(TEST_USER_ID)

    subj_res = await async_client.get(
        f"{BASE}/internal/subject-access/revenue.campaign/{cid}", params={"action": "attach"}
    )
    assert subj_res.status_code == 200 and "Org A Campaign" in subj_res.json()["label"]

    # Permission checks: reader can read but gets 403 on write/import/daily; no-perm gets 403 on read
    orig = app.dependency_overrides[get_actor]
    try:
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Reader",
            is_superuser=False,
            permissions=frozenset({CAMPAIGN_READ}),
        )
        assert (await async_client.get(f"{BASE}/campaigns")).status_code == 200
        assert (
            await async_client.post(f"{BASE}/campaigns", json={"name": "No", "platform": "google"})
        ).status_code == 403
        assert (
            await async_client.post(f"{BASE}/campaigns/{cid}/daily", json={"metric_date": "2026-12-05", "spend": 1})
        ).status_code == 403

        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="NoAccess",
            is_superuser=False,
            permissions=frozenset(),
        )
        assert (await async_client.get(f"{BASE}/campaigns")).status_code == 403
        assert (await async_client.get(f"{BASE}/campaigns/summary")).status_code == 403
    finally:
        app.dependency_overrides[get_actor] = orig
