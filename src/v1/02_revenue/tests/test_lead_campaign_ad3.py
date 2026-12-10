"""Tests for AD-3: Lead <-> campaign linking, import/website matching, and non-destructive legacy suggestions."""

import uuid

import pytest
from sqlalchemy import select

from dependencies import get_actor
from main import app
from models.lead import Lead
from permissions import CAMPAIGN_MANAGE, CAMPAIGN_READ, LEAD_IMPORT, LEAD_READ, LEAD_WRITE
from services.identity_client import Actor
from services.website_lead_import import import_new_enquiries
from services.website_leads_client import parse_website_lead
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
CONSENT = {"given": True, "text": "I agree to be contacted about my enquiry.", "channel": "web"}


async def test_lead_create_update_filter_and_clear_campaign(async_client):
    c1 = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Diwali Search 2026",
                "platform": "google",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 30000,
                "utm_campaign": "diwali_search_26",
            },
        )
    ).json()
    c2 = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Meta Retargeting",
                "platform": "meta",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 15000,
            },
        )
    ).json()

    # 1. Manual create with explicit campaign_id
    l1_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "source": "campaign",
            "contact_name": "Ananya Iyer",
            "contact_email": "ananya@example.com",
            "campaign_ref": "legacy-tag-kept",
            "campaign_id": c1["id"],
            "consent": CONSENT,
        },
    )
    assert l1_res.status_code == 201, l1_res.text
    l1 = l1_res.json()
    assert l1["campaign_id"] == c1["id"]
    assert l1["campaign"]["campaign_no"] == c1["campaign_no"]
    assert l1["campaign"]["name"] == "Diwali Search 2026"
    assert l1["campaign_ref"] == "legacy-tag-kept"

    # 2. Manual create with campaign_ref matching utm_campaign auto-links campaign_id
    l2_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "source": "campaign",
            "contact_name": "Rohan Bose",
            "contact_email": "rohan@example.com",
            "campaign_ref": "  DIWALI_SEARCH_26  ",
            "consent": CONSENT,
        },
    )
    assert l2_res.status_code == 201, l2_res.text
    l2 = l2_res.json()
    assert l2["campaign_id"] == c1["id"]
    assert l2["campaign_ref"] == "  DIWALI_SEARCH_26  "

    # 3. Manual create without campaign
    l3 = (
        await async_client.post(
            f"{BASE}/leads",
            json={
                "source": "referral",
                "contact_name": "Vikram Seth",
                "contact_email": "vikram@example.com",
                "consent": CONSENT,
            },
        )
    ).json()
    assert l3["campaign_id"] is None

    # Filter list_leads by campaign_id
    filtered = (await async_client.get(f"{BASE}/leads", params={"campaign_id": c1["id"]})).json()
    assert {row["id"] for row in filtered["data"]} == {l1["id"], l2["id"]}

    # 4. PATCH lead to switch campaign, then clear campaign_id=null without touching campaign_ref
    patch_res = await async_client.patch(
        f"{BASE}/leads/{l1['id']}",
        headers={"If-Match": f'"{l1["version"]}"'},
        json={"campaign_id": c2["id"]},
    )
    assert patch_res.status_code == 200, patch_res.text
    patched = patch_res.json()
    assert patched["campaign_id"] == c2["id"]
    assert patched["campaign"]["name"] == "Meta Retargeting"
    assert patched["campaign_ref"] == "legacy-tag-kept"

    clear_res = await async_client.patch(
        f"{BASE}/leads/{l1['id']}",
        headers={"If-Match": f'"{patched["version"]}"'},
        json={"campaign_id": None},
    )
    assert clear_res.status_code == 200, clear_res.text
    assert clear_res.json()["campaign_id"] is None
    assert clear_res.json()["campaign"] is None
    assert clear_res.json()["campaign_ref"] == "legacy-tag-kept"


async def test_lead_import_and_website_import_match_campaigns(async_client, db_session):
    camp = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Winter Promo Ads",
                "platform": "meta",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "total",
                "budget_amount": 40000,
                "utm_campaign": "winter_promo_meta",
            },
        )
    ).json()

    # 1. Lead CSV import matching campaign by utm_campaign and by exact name, keeping unmatched company_ref
    job_res = await async_client.post(
        f"{BASE}/lead-imports",
        json={"file_name": "leads.csv", "total_rows": 3, "update_existing": True},
    )
    assert job_res.status_code == 201
    job_id = job_res.json()["id"]

    check_res = await async_client.post(
        f"{BASE}/lead-imports/{job_id}/rows",
        json={
            "rows": [
                {
                    "row_no": 2,
                    "values": {
                        "external_ref": "EXT-AD3-1",
                        "contact_name": "Meera Nair",
                        "contact_email": "meera@example.com",
                        "source": "campaign",
                        "campaign": "winter_promo_meta",
                    },
                },
                {
                    "row_no": 3,
                    "values": {
                        "external_ref": "EXT-AD3-2",
                        "contact_name": "Kabir Mehta",
                        "contact_email": "kabir@example.com",
                        "source": "campaign",
                        "campaign": "Winter Promo Ads",
                    },
                },
                {
                    "row_no": 4,
                    "values": {
                        "external_ref": "EXT-AD3-3",
                        "contact_name": "Sonia Kapoor",
                        "contact_email": "sonia@example.com",
                        "source": "campaign",
                        "campaign": "Unlinked Offline Flyer",
                    },
                },
            ]
        },
    )
    assert check_res.status_code == 200, check_res.text

    run_res = await async_client.post(f"{BASE}/lead-imports/{job_id}/run", json={"skip_errors": False})
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["created"] == 3

    # 2. Website enquiry import with utm_campaign + utm object
    website_enquiries = [
        parse_website_lead(
            {
                "id": "web-utm-1",
                "name": "Dev Patel",
                "email": "dev@example.com",
                "source": "Landing Page",
                "packageCategory": "Growth",
                "status": "new",
                "created_at": "2026-12-01T10:00:00Z",
                "utm_campaign": "winter_promo_meta",
            }
        ),
        parse_website_lead(
            {
                "id": "web-utm-2",
                "name": "Nisha Rao",
                "email": "nisha@example.com",
                "source": "Landing Page",
                "packageCategory": "Growth",
                "status": "new",
                "created_at": "2026-12-01T11:00:00Z",
                "utm": {"campaign": "Unknown Web Campaign"},
            }
        ),
    ]
    created_web = await import_new_enquiries(db_session, website_enquiries, TEST_ORG_ID)
    await db_session.commit()
    assert len(created_web) == 2

    leads = (await async_client.get(f"{BASE}/leads")).json()["data"]
    by_name = {row["contact_name"]: row for row in leads}
    assert by_name["Meera Nair"]["campaign_id"] == camp["id"]
    assert by_name["Meera Nair"]["campaign_ref"] == "winter_promo_meta"
    assert by_name["Kabir Mehta"]["campaign_id"] == camp["id"]
    assert by_name["Kabir Mehta"]["campaign_ref"] == "Winter Promo Ads"
    assert by_name["Sonia Kapoor"]["campaign_id"] is None
    assert by_name["Sonia Kapoor"]["campaign_ref"] == "Unlinked Offline Flyer"
    assert by_name["Dev Patel"]["campaign_id"] == camp["id"]
    assert by_name["Dev Patel"]["campaign_ref"] == "winter_promo_meta"
    assert by_name["Dev Patel"]["attributes"].get("utm_campaign") == "winter_promo_meta"
    assert by_name["Nisha Rao"]["campaign_id"] is None
    assert by_name["Nisha Rao"]["campaign_ref"] == "Unknown Web Campaign"


async def test_legacy_lead_match_suggestions_and_confirmed_apply(async_client, db_session):
    camp = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Diwali-2025",
                "platform": "google",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "total",
                "budget_amount": 25000,
                "utm_campaign": "diwali_2025",
            },
        )
    ).json()

    # Seed unlinked legacy leads directly with free-text company_ref
    l1 = Lead(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="LD-LEG-1",
        contact_name="Legacy One",
        contact_email="l1@example.com",
        company_ref="Diwali 2025",
        source="campaign",
        status="new",
        version=1,
    )
    l2 = Lead(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="LD-LEG-2",
        contact_name="Legacy Two",
        contact_email="l2@example.com",
        company_ref="Diwali 2025",
        source="campaign",
        status="contacted",
        version=2,
    )
    l3 = Lead(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        name="LD-LEG-3",
        contact_name="Legacy Unmatched",
        contact_email="l3@example.com",
        company_ref="Old Print Ad",
        source="campaign",
        status="new",
        version=1,
    )
    db_session.add_all([l1, l2, l3])
    await db_session.commit()

    # 1. GET suggestions is non-destructive
    sugg_res = await async_client.get(f"{BASE}/campaigns/legacy-lead-matches")
    assert sugg_res.status_code == 200, sugg_res.text
    suggestions = {row["company_ref"]: row for row in sugg_res.json()}
    assert suggestions["Diwali 2025"]["lead_count"] == 2
    assert suggestions["Diwali 2025"]["suggested_campaign_id"] == camp["id"]
    assert suggestions["Diwali 2025"]["match_reason"] == "similar_name"
    assert suggestions["Old Print Ad"]["lead_count"] == 1
    assert suggestions["Old Print Ad"]["suggested_campaign_id"] is None

    db_l1 = (await db_session.execute(select(Lead).where(Lead.id == l1.id))).scalar_one()
    assert db_l1.campaign_id is None  # Nothing overwritten by GET

    # 2. Confirm apply ONLY for "Diwali 2025"
    apply_res = await async_client.post(
        f"{BASE}/campaigns/legacy-lead-matches/apply",
        json={"mappings": [{"company_ref": "Diwali 2025", "campaign_id": camp["id"]}]},
    )
    assert apply_res.status_code == 200, apply_res.text
    assert apply_res.json() == {"matched_groups": 1, "updated_leads": 2}

    l1_id, l2_id, l3_id = l1.id, l2.id, l3.id
    db_session.expire_all()
    for lead_id_val, expected_ver in ((l1_id, 2), (l2_id, 3)):
        refreshed = (await db_session.execute(select(Lead).where(Lead.id == lead_id_val))).scalar_one()
        assert refreshed.campaign_id == uuid.UUID(camp["id"])
        assert refreshed.company_ref == "Diwali 2025"  # Free-text company_ref preserved
        assert refreshed.version == expected_ver

    untouched = (await db_session.execute(select(Lead).where(Lead.id == l3_id))).scalar_one()
    assert untouched.campaign_id is None
    assert untouched.company_ref == "Old Print Ad"

    # Subsequent suggestion check only shows remaining unlinked text
    remaining = (await async_client.get(f"{BASE}/campaigns/legacy-lead-matches")).json()
    assert [r["company_ref"] for r in remaining] == ["Old Print Ad"]


async def test_lead_campaign_permissions_and_tenant_isolation(async_client, db_session):
    other_org = uuid.uuid4()

    # Create campaign in Org A
    c_org_a = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Org A Search",
                "platform": "google",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 10000,
                "utm_campaign": "shared_utm_name",
            },
        )
    ).json()

    l_org_a = (
        await async_client.post(
            f"{BASE}/leads",
            json={
                "source": "campaign",
                "contact_name": "Org A Lead",
                "contact_email": "orga@example.com",
                "campaign_ref": "Legacy Org A",
                "consent": CONSENT,
            },
        )
    ).json()

    orig = app.dependency_overrides[get_actor]
    try:
        # Read-only campaign user cannot apply legacy matches
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Reader",
            is_superuser=False,
            permissions=frozenset({CAMPAIGN_READ, LEAD_READ, LEAD_WRITE}),
        )
        denied_apply = await async_client.post(
            f"{BASE}/campaigns/legacy-lead-matches/apply",
            json={"mappings": [{"company_ref": "Legacy Org A", "campaign_id": c_org_a["id"]}]},
        )
        assert denied_apply.status_code == 403

        # User without CAMPAIGN_READ cannot inspect legacy suggestions
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="NoCamp",
            is_superuser=False,
            permissions=frozenset({LEAD_READ, LEAD_WRITE, LEAD_IMPORT}),
        )
        denied_sugg = await async_client.get(f"{BASE}/campaigns/legacy-lead-matches")
        assert denied_sugg.status_code == 403

        # Org B admin cannot link Org A campaign to Org B lead or import into Org A campaign
        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=uuid.uuid4(),
            organization_id=other_org,
            user_type="employee",
            name="Org B Admin",
            is_superuser=False,
            permissions=frozenset({CAMPAIGN_READ, CAMPAIGN_MANAGE, LEAD_READ, LEAD_WRITE, LEAD_IMPORT}),
        )
        cross_lead = await async_client.post(
            f"{BASE}/leads",
            json={
                "source": "campaign",
                "contact_name": "Org B Lead",
                "contact_email": "orgb@example.com",
                "campaign_id": c_org_a["id"],
                "consent": CONSENT,
            },
        )
        assert cross_lead.status_code == 404

        org_b_sugg = await async_client.get(f"{BASE}/campaigns/legacy-lead-matches")
        assert org_b_sugg.status_code == 200
        assert org_b_sugg.json() == []

        cross_apply = await async_client.post(
            f"{BASE}/campaigns/legacy-lead-matches/apply",
            json={"mappings": [{"company_ref": "Legacy Org A", "campaign_id": c_org_a["id"]}]},
        )
        assert cross_apply.status_code == 404

        # Website import in Org B must not link Org A campaign even if utm matches
        web_b = await import_new_enquiries(
            db_session,
            [
                parse_website_lead(
                    {
                        "id": "web-b-1",
                        "name": "Org B Web",
                        "email": "webb@example.com",
                        "source": "Landing",
                        "status": "new",
                        "created_at": "2026-12-01T12:00:00Z",
                        "utm_campaign": "shared_utm_name",
                    }
                )
            ],
            other_org,
        )
        assert len(web_b) == 1
        assert web_b[0].campaign_id is None
    finally:
        app.dependency_overrides[get_actor] = orig
