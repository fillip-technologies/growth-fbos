"""M1 Tender & bid management: CRUD, checklist, Document pack, go/no-bid, EMD, bid submit, win rate."""
import uuid

import pytest

import permissions
from tests.test_permissions import client_as  # noqa: F401
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

TENDERS = f"{BASE}/tenders"


async def test_tender_full_lifecycle_checklist_docs_emd_submit_and_win_rate(async_client):
    # Create tender in draft.
    res = await async_client.post(
        TENDERS,
        json={
            "reference_no": "NHAI/2026/IT-44",
            "title": "Highway Telemetry Modernization",
            "authority_name": "NHAI",
            "estimated_value": 1500000,
            "tender_fee": 5000,
            "emd_amount": 50000,
            "emd_mode": "bg",
            "publish_date": "2026-12-01",
            "submission_deadline": "2026-12-20T17:00:00",
        },
    )
    assert res.status_code == 201, res.text
    t1 = res.json()
    assert t1["tender_no"].startswith("TND-") and t1["status"] == "draft" and t1["emd_status"] == "pending"

    # Populate eligibility checklist -> moves status to evaluating.
    chk = await async_client.put(
        f"{TENDERS}/{t1['id']}/checklist",
        json={
            "items": [
                {"category": "eligibility", "criterion": "ISO 9001 Certified", "met": True},
                {"category": "commercial", "criterion": "Turnover >= 5 Cr", "met": True},
            ]
        },
    )
    assert chk.status_code == 200 and chk.json()["status"] == "evaluating"
    assert len(chk.json()["checklist"]) == 2

    # Add required document pack item & confirm submission refuses until submitted=True.
    doc_res = await async_client.post(
        f"{TENDERS}/{t1['id']}/documents",
        json={"title": "Audited Balance Sheet", "section": "eligibility", "required": True, "submitted": False},
    )
    assert doc_res.status_code == 201
    doc_item = doc_res.json()

    # Decision go -> preparing.
    go_res = await async_client.post(
        f"{TENDERS}/{t1['id']}/decision",
        json={"decision": "go", "notes": "All eligibility criteria met"},
    )
    assert go_res.status_code == 200 and go_res.json()["status"] == "preparing"

    # Submit refuses without required document submitted.
    missing_doc = await async_client.post(
        f"{TENDERS}/{t1['id']}/submit",
        json={"technical_bid_summary": "Architecture submitted", "financial_bid_amount": 1420000},
    )
    assert missing_doc.status_code == 422

    # Link Document ID and mark submitted.
    doc_id = str(uuid.uuid4())
    upd_doc = await async_client.patch(
        f"{TENDERS}/{t1['id']}/documents/{doc_item['id']}",
        json={"document_id": doc_id, "submitted": True},
    )
    assert upd_doc.status_code == 200 and upd_doc.json()["document_id"] == doc_id

    # Update EMD paid.
    emd_res = await async_client.post(
        f"{TENDERS}/{t1['id']}/emd",
        json={"emd_status": "paid", "emd_reference": "BG-998811", "emd_paid_at": "2026-12-05"},
    )
    assert emd_res.status_code == 200 and emd_res.json()["emd_status"] == "paid"

    # Submit technical + financial bid -> submitted.
    sub_res = await async_client.post(
        f"{TENDERS}/{t1['id']}/submit",
        json={"technical_bid_summary": "Technical deck & compliance matrix", "financial_bid_amount": 1420000},
    )
    assert sub_res.status_code == 200 and sub_res.json()["status"] == "submitted"
    assert sub_res.json()["financial_bid_amount"] == 1420000.0

    # Shortlisted -> Won moves paid EMD to refund_due automatically.
    short_res = await async_client.post(f"{TENDERS}/{t1['id']}/outcome", json={"status": "shortlisted"})
    assert short_res.status_code == 200 and short_res.json()["status"] == "shortlisted"

    won_res = await async_client.post(
        f"{TENDERS}/{t1['id']}/outcome",
        json={"status": "won", "awarded_value": 1400000, "award_date": "2026-12-28"},
    )
    assert won_res.status_code == 200
    w = won_res.json()
    assert (w["status"], w["awarded_value"], w["emd_status"]) == ("won", 1400000.0, "refund_due")

    # Second tender lost, third tender no_bid -> summary win rate = 50%.
    t2 = (
        await async_client.post(
            TENDERS,
            json={"reference_no": "NIC/2026/02", "title": "CMS Revamp", "authority_name": "NIC", "estimated_value": 500000},
        )
    ).json()
    await async_client.post(f"{TENDERS}/{t2['id']}/decision", json={"decision": "go"})
    await async_client.post(f"{TENDERS}/{t2['id']}/submit", json={"financial_bid_amount": 480000})
    await async_client.post(f"{TENDERS}/{t2['id']}/outcome", json={"status": "lost", "loss_reason": "L2 pricing"})

    t3 = (
        await async_client.post(
            TENDERS,
            json={"reference_no": "PWD/2026/03", "title": "Hardware Supply", "authority_name": "PWD", "estimated_value": 200000},
        )
    ).json()
    no_go = await async_client.post(f"{TENDERS}/{t3['id']}/decision", json={"decision": "no_go", "notes": "Not core"})
    assert no_go.json()["status"] == "no_bid"
    assert (await async_client.post(f"{TENDERS}/{t3['id']}/submit", json={"financial_bid_amount": 100})).status_code == 409

    # Filter & summary assertions.
    listed = await async_client.get(TENDERS, params={"q": "Telemetry"})
    assert listed.status_code == 200 and [x["tender_no"] for x in listed.json()["data"]] == [t1["tender_no"]]

    summary = (await async_client.get(f"{TENDERS}/summary")).json()
    assert summary["total"] == 3
    assert (summary["won"], summary["lost"], summary["no_bid"]) == (1, 1, 1)
    assert summary["win_rate_pct"] == 50.0
    assert summary["total_awarded_value"] == 1400000.0
    assert summary["emd_held_amount"] == 50000.0


async def test_tender_update_requires_etag(async_client):
    created = (
        await async_client.post(
            TENDERS,
            json={"reference_no": "REF-1", "title": "Portal Bid", "authority_name": "State IT"},
        )
    ).json()
    assert (await async_client.patch(f"{TENDERS}/{created['id']}", json={"title": "X"})).status_code == 428
    assert (
        await async_client.patch(f"{TENDERS}/{created['id']}", json={"title": "X"}, headers={"If-Match": '"99"'})
    ).status_code == 412
    ok_upd = await async_client.patch(
        f"{TENDERS}/{created['id']}", json={"title": "Portal Bid Rev"}, headers={"If-Match": '"1"'}
    )
    assert ok_upd.status_code == 200 and ok_upd.json()["version"] == 2


async def test_tender_permissions_guard_read_and_write(client_as):
    reader = client_as(permissions.TENDER_READ)
    assert (await reader.get(TENDERS)).status_code == 200
    assert (await reader.get(f"{TENDERS}/summary")).status_code == 200
    assert (
        await reader.post(TENDERS, json={"reference_no": "R2", "title": "NoWrite", "authority_name": "Auth"})
    ).status_code == 403
