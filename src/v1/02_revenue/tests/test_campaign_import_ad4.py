"""Tests for AD-4: Check-first Google Ads & Meta CSV daily results import, atomic rollback, Rule 6 & security."""

from datetime import date
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from dependencies import get_actor
from main import app
from models.campaign import AdCampaignDaily
from models.outbox import Outbox
from permissions import CAMPAIGN_MANAGE, CAMPAIGN_READ
from services import campaign_import
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def test_google_ads_and_meta_csv_check_first_and_run(async_client, db_session):
    c_google = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Q4 Google Search",
                "platform": "google",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 50000,
                "utm_campaign": "q4_google_search",
            },
        )
    ).json()
    c_meta = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={
                "name": "Meta Diwali Retargeting",
                "platform": "meta",
                "objective": "leads",
                "for_whom": "company",
                "budget_type": "monthly",
                "budget_amount": 30000,
                "utm_campaign": "meta_diwali",
            },
        )
    ).json()

    fmt_res = await async_client.get(f"{BASE}/campaigns/daily-imports/format")
    assert fmt_res.status_code == 200
    assert "Cost (INR)" in fmt_res.json()["template_csv"]

    # 1. Google Ads CSV export (includes 2 banner rows + fractional conversion + bottom Total row)
    google_csv = "\n".join(
        [
            "Campaign daily report",
            '"1 Dec 2026 - 2 Dec 2026"',
            "Day,Campaign,Cost (INR),Impr.,Clicks,Conversions",
            '2026-12-01,Q4 Google Search,"₹1,250.50","12,400",310,4',
            '02/12/2026,q4_google_search,"INR 1,500.00","15,000",390,3.5',
            'Total: Search,--,"₹2,750.50","27,400",700,7.5',
        ]
    )
    check_res = await async_client.post(
        f"{BASE}/campaigns/daily-imports/check",
        json={
            "file_name": "google_dec.csv",
            "platform_hint": "google_ads",
            "csv_text": google_csv,
        },
    )
    assert check_res.status_code == 201, check_res.text
    checked = check_res.json()
    imp = checked["campaign_import"]
    assert imp["status"] == "checking"
    assert imp["total_rows"] == 2
    assert imp["to_create"] == 2
    assert imp["error_rows"] == 0
    assert len(checked["rows"]) == 2
    assert checked["rows"][0]["spend"] == 1250.5
    assert checked["rows"][1]["conversions"] == 4
    assert any("Rounded fractional" in w["message"] for w in checked["rows"][1]["warnings"])

    # Nothing written during check phase!
    daily_before = (
        await async_client.get(f"{BASE}/campaigns/{c_google['id']}/daily")
    ).json()
    assert daily_before == []

    # Run import
    run_res = await async_client.post(
        f"{BASE}/campaigns/daily-imports/{imp['id']}/run",
        json={"skip_errors": False},
    )
    assert run_res.status_code == 200, run_res.text
    ran = run_res.json()
    assert ran["status"] == "imported"
    assert ran["created"] == 2
    assert ran["updated"] == 0

    daily_after = (await async_client.get(f"{BASE}/campaigns/{c_google['id']}/daily")).json()
    assert len(daily_after) == 2
    assert all(row["source"] == "csv_import" for row in daily_after)
    assert daily_after[0]["spend"] == 1250.5
    assert daily_after[1]["spend"] == 1500.0

    # Campaign totals reflect imported spend
    g_detail = (await async_client.get(f"{BASE}/campaigns/{c_google['id']}")).json()
    assert g_detail["totals"]["spend"] == 2750.5
    assert g_detail["totals"]["impressions"] == 27400
    assert g_detail["totals"]["clicks"] == 700
    assert g_detail["status"] == "draft"  # Import does not change campaign status

    # Rule 6: zero outbox/notification rows produced
    outbox_rows = (await db_session.execute(select(Outbox))).scalars().all()
    assert outbox_rows == []

    # 2. Meta Ads CSV single-campaign import with overwrite behavior
    seed_day = await async_client.post(
        f"{BASE}/campaigns/{c_meta['id']}/daily",
        json={"metric_date": "2026-12-01", "spend": 900, "impressions": 5000, "clicks": 100, "leads_reported": 5},
    )
    assert seed_day.status_code == 200

    meta_csv = "\ufeffReporting starts,Campaign name,Amount spent (INR),Impressions,Clicks (all),Results\n" + "\n".join(
        [
            '2026-12-01,Meta Diwali Retargeting,"1,100.00",8000,190,8',
            '2026-12-02,Meta Diwali Retargeting,"1,300.00",9200,210,11',
            ',Total,,,',
        ]
    )

    # First check with overwrite_existing=False -> 1 skip, 1 create
    skip_check = (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/check",
            json={
                "campaign_id": c_meta["id"],
                "file_name": "meta_skip.csv",
                "platform_hint": "meta",
                "overwrite_existing": False,
                "csv_text": meta_csv,
            },
        )
    ).json()
    assert skip_check["campaign_import"]["to_create"] == 1
    assert skip_check["campaign_import"]["to_skip"] == 1
    skip_run = (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/{skip_check['campaign_import']['id']}/run",
            json={"skip_errors": False},
        )
    ).json()
    assert skip_run["created"] == 1
    assert skip_run["skipped"] == 1

    meta_days = (await async_client.get(f"{BASE}/campaigns/{c_meta['id']}/daily")).json()
    assert meta_days[0]["spend"] == 900.0  # Unchanged because overwrite_existing=False
    assert meta_days[1]["spend"] == 1300.0
    assert meta_days[1]["leads_reported"] == 11

    # Next check with overwrite_existing=True -> updates Dec 1
    ow_check = (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/check",
            json={
                "campaign_id": c_meta["id"],
                "file_name": "meta_overwrite.csv",
                "platform_hint": "meta",
                "overwrite_existing": True,
                "csv_text": meta_csv,
            },
        )
    ).json()
    assert ow_check["campaign_import"]["to_update"] == 2
    ow_run = (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/{ow_check['campaign_import']['id']}/run",
            json={"skip_errors": False},
        )
    ).json()
    assert ow_run["updated"] == 2
    meta_days_after = (await async_client.get(f"{BASE}/campaigns/{c_meta['id']}/daily")).json()
    assert meta_days_after[0]["spend"] == 1100.0
    assert meta_days_after[0]["leads_reported"] == 8


async def test_daily_import_validation_batch_flow_and_atomic_rollback(async_client, db_session, monkeypatch):
    camp = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={"name": "Atomic Check Campaign", "platform": "google"},
        )
    ).json()

    # Start a 2-row job manually
    start_res = await async_client.post(
        f"{BASE}/campaigns/daily-imports",
        json={"campaign_id": camp["id"], "file_name": "batch.csv", "platform_hint": "google_ads", "total_rows": 2},
    )
    assert start_res.status_code == 201
    job_id = start_res.json()["id"]

    # Check only row 2 first -> run must fail with 409 NOT_CHECKED
    check1 = await async_client.post(
        f"{BASE}/campaigns/daily-imports/{job_id}/rows",
        json={"rows": [{"row_no": 2, "values": {"Day": "2026-12-03", "Cost": "100", "Clicks": "10"}}]},
    )
    assert check1.status_code == 200
    assert (await async_client.post(f"{BASE}/campaigns/daily-imports/{job_id}/run", json={})).status_code == 409

    # Send bad row 3 (negative spend) -> error row blocks run without skip_errors
    check2 = await async_client.post(
        f"{BASE}/campaigns/daily-imports/{job_id}/rows",
        json={"rows": [{"row_no": 3, "values": {"Day": "2026-12-04", "Cost": "-50", "Clicks": "5"}}]},
    )
    assert check2.status_code == 200
    assert check2.json()["campaign_import"]["error_rows"] == 1
    assert (await async_client.post(f"{BASE}/campaigns/daily-imports/{job_id}/run", json={"skip_errors": False})).status_code == 409

    probs = (
        await async_client.get(f"{BASE}/campaigns/daily-imports/{job_id}/rows", params={"problems_only": "true"})
    ).json()
    assert len(probs["data"]) == 1
    assert probs["data"][0]["row_no"] == 3

    # Fix row 3
    fix = await async_client.post(
        f"{BASE}/campaigns/daily-imports/{job_id}/rows",
        json={"rows": [{"row_no": 3, "values": {"Day": "2026-12-04", "Cost": "250", "Clicks": "15"}}]},
    )
    assert fix.status_code == 200
    assert fix.json()["campaign_import"]["error_rows"] == 0

    # Simulate DB write failure mid-transaction -> atomic rollback leaves zero rows in ad_campaign_daily
    async def boom(*_args, **_kwargs):
        # First add a row in session before failing so we prove full rollback
        _args[0].add(
            AdCampaignDaily(
                id=uuid.uuid4(),
                organization_id=TEST_ORG_ID,
                campaign_id=uuid.UUID(camp["id"]),
                metric_date=date(2026, 12, 3),
                spend=100,
                source="csv_import",
            )
        )
        await _args[0].flush()
        raise SQLAlchemyError("disk full simulated")

    monkeypatch.setattr(campaign_import, "_write_rows", boom)
    fail_res = await async_client.post(
        f"{BASE}/campaigns/daily-imports/{job_id}/run",
        json={"skip_errors": False},
    )
    assert fail_res.status_code == 500
    monkeypatch.undo()

    daily_rows = (
        await db_session.execute(
            select(AdCampaignDaily).where(AdCampaignDaily.campaign_id == uuid.UUID(camp["id"]))
        )
    ).scalars().all()
    assert daily_rows == []

    failed_job = (await async_client.get(f"{BASE}/campaigns/daily-imports/{job_id}")).json()
    assert failed_job["status"] == "failed"
    assert "nothing was imported" in failed_job["failure"].lower()


async def test_daily_import_permissions_and_tenant_isolation(async_client):
    camp = (
        await async_client.post(
            f"{BASE}/campaigns",
            json={"name": "Scoped Daily Camp", "platform": "meta"},
        )
    ).json()
    checked = (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/check",
            json={
                "campaign_id": camp["id"],
                "file_name": "meta.csv",
                "csv_text": "Day,Spend\n2026-12-01,200\n",
            },
        )
    ).json()
    imp_id = checked["campaign_import"]["id"]

    other_org = str(uuid.uuid4())
    # Second org cannot see or run Org A's import, nor check against Org A's campaign
    assert (
        await async_client.get(f"{BASE}/campaigns/daily-imports/{imp_id}", headers={"X-Organization-Id": other_org})
    ).status_code == 404
    assert (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/{imp_id}/run",
            json={},
            headers={"X-Organization-Id": other_org},
        )
    ).status_code == 404
    assert (
        await async_client.post(
            f"{BASE}/campaigns/daily-imports/check",
            json={
                "campaign_id": camp["id"],
                "file_name": "cross.csv",
                "csv_text": "Day,Spend\n2026-12-01,200\n",
            },
            headers={"X-Organization-Id": other_org},
        )
    ).status_code == 404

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
        assert (await async_client.get(f"{BASE}/campaigns/daily-imports/format")).status_code == 200
        assert (
            await async_client.post(
                f"{BASE}/campaigns/daily-imports/check",
                json={"file_name": "x.csv", "csv_text": "Day,Spend\n2026-12-01,100\n"},
            )
        ).status_code == 403
        assert (
            await async_client.post(f"{BASE}/campaigns/daily-imports/{imp_id}/run", json={})
        ).status_code == 403

        app.dependency_overrides[get_actor] = lambda: Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="None",
            is_superuser=False,
            permissions=frozenset(),
        )
        assert (await async_client.get(f"{BASE}/campaigns/daily-imports/format")).status_code == 403
        assert (await async_client.get(f"{BASE}/campaigns/daily-imports/{imp_id}")).status_code == 403
    finally:
        app.dependency_overrides[get_actor] = orig


# --- Meta "Results" by objective, tab-separated exports ---------------------------------------


async def test_result_metric_follows_indicator_then_objective():
    assert campaign_import.result_metric("actions:onsite_conversion.lead_grouped", "traffic") == "leads_reported"
    assert campaign_import.result_metric("actions:link_click", "leads") == "clicks"
    assert campaign_import.result_metric("actions:offsite_conversion.fb_pixel_purchase", None) == "conversions"
    assert campaign_import.result_metric("reach", "leads") is None
    assert campaign_import.result_metric(None, "leads") == "leads_reported"
    assert campaign_import.result_metric(None, "traffic") == "clicks"
    assert campaign_import.result_metric(None, "sales") == "conversions"
    assert campaign_import.result_metric(None, "app_promotion") == "conversions"
    assert campaign_import.result_metric(None, "awareness") is None
    assert campaign_import.result_metric(None, "engagement") is None


async def test_results_go_to_the_metric_the_campaign_counts():
    traffic = campaign_import.check_values(
        {"Reporting starts": "2026-12-01", "Amount spent (INR)": "500", "Impressions": "9000", "Results": "120"}
    )
    campaign_import.apply_results(traffic, "traffic")
    assert traffic.data["clicks"] == 120
    assert traffic.data["leads_reported"] == 0
    assert "_explicit" not in traffic.data

    # A file's own Link clicks column wins over Results counted as clicks.
    own_clicks = campaign_import.check_values(
        {"Day": "2026-12-01", "Spend": "500", "Link clicks": "90", "Results": "120", "Result indicator": "actions:link_click"}
    )
    campaign_import.apply_results(own_clicks, "leads")
    assert own_clicks.data["clicks"] == 90
    assert own_clicks.data["leads_reported"] == 0

    awareness = campaign_import.check_values({"Day": "2026-12-01", "Spend": "500", "Results": "40000"})
    campaign_import.apply_results(awareness, "awareness")
    assert awareness.data["leads_reported"] == 0
    assert awareness.data["clicks"] == 0
    assert any("not stored" in w.message for w in awareness.warnings)


async def test_tab_separated_utf16_meta_export_is_read():
    text = "Reporting starts\tCampaign name\tAmount spent (INR)\tResults\tResult indicator\n2026-12-01\tX\t1,200.50\t7\tactions:onsite_conversion.lead_grouped\n"
    # What a UTF-16 file looks like when read as bytes-to-text without decoding.
    rows = campaign_import.parse_csv_rows("﻿" + text)
    assert len(rows) == 1
    assert rows[0].values["Amount spent (INR)"] == "1,200.50"
    rows_nul = campaign_import.parse_csv_rows("\x00".join(text))
    assert rows_nul[0].values["Results"] == "7"
