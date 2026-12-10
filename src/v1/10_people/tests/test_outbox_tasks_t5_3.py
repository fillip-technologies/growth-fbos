"""Tests for T5-3: People hiring & onboarding linked-task outbox events."""

from datetime import date, datetime, timedelta, timezone
import json
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.platform import Outbox
from services.identity_client import Actor
from services.outbox_tasks import CLOSE_EVENT, UPSERT_EVENT, relay_pending
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"


async def test_hiring_and_onboarding_outbox_events_and_retry(async_client, db_session, test_engine):
    # Seed an active interviewer worker with user_id
    interviewer_uid = TEST_USER_ID
    recruiter_uid = uuid.uuid4()
    w_res = await async_client.post(
        f"{BASE}/workers",
        json={
            "worker_code": "EMP-INT-1",
            "first_name": "Interviewer",
            "last_name": "Kim",
            "work_email": "kim@example.com",
            "user_id": str(interviewer_uid),
            "designation": "Staff Engineer",
            "employment_type": "full_time",
            "date_of_joining": "2025-01-10",
            "status": "active",
        },
    )
    assert w_res.status_code == 201, w_res.text
    interviewer_worker_id = w_res.json()["id"]

    # 1. Open job requisition -> people.opening.opened
    req_res = await async_client.post(
        f"{BASE}/requisitions",
        json={
            "title": "Product Designer",
            "department": "Design",
            "recruiter_id": str(recruiter_uid),
            "openings_count": 1,
            "target_start_date": "2026-12-28",
        },
    )
    assert req_res.status_code == 201, req_res.text
    req_id = req_res.json()["id"]

    cand_res = await async_client.post(
        f"{BASE}/candidates",
        json={"first_name": "Maya", "last_name": "Lin", "email": "maya@example.com"},
    )
    assert cand_res.status_code == 201, cand_res.text
    cand_id = cand_res.json()["id"]

    app_res = await async_client.post(
        f"{BASE}/applications",
        json={"candidate_id": cand_id, "requisition_id": req_id},
    )
    assert app_res.status_code == 201, app_res.text
    app_id = app_res.json()["id"]

    # 2. Schedule interview -> people.interview.scheduled due at scheduled_at for interviewer_user_id
    iv_time = datetime(2026, 12, 18, 11, 30, tzinfo=timezone.utc)
    iv_res = await async_client.post(
        f"{BASE}/applications/{app_id}/interviews",
        json={
            "round_name": "Portfolio Review",
            "interviewer_worker_id": interviewer_worker_id,
            "scheduled_at": iv_time.isoformat(),
            "duration_minutes": 45,
        },
    )
    assert iv_res.status_code == 201, iv_res.text
    iv_id = iv_res.json()["id"]

    # 3. Submit interview feedback -> closes :conduct
    fb_res = await async_client.post(
        f"{BASE}/interviews/{iv_id}/feedback",
        json={"overall_recommendation": "strong_yes", "feedback_notes": "Great portfolio"},
    )
    assert fb_res.status_code == 201, fb_res.text

    # Schedule second interview and cancel it -> also closes :conduct
    iv2_res = await async_client.post(
        f"{BASE}/applications/{app_id}/interviews",
        json={
            "round_name": "Culture Chat",
            "interviewer_worker_id": interviewer_worker_id,
            "scheduled_at": iv_time.isoformat(),
        },
    )
    assert iv2_res.status_code == 201
    iv2_id = iv2_res.json()["id"]
    cancel_iv = await async_client.patch(f"{BASE}/interviews/{iv2_id}", json={"status": "cancelled"})
    assert cancel_iv.status_code == 200, cancel_iv.text

    # 4. Create draft offer -> approve -> people.offer.approved -> send -> closes :send
    offer_res = await async_client.post(
        f"{BASE}/applications/{app_id}/offers",
        json={
            "candidate_id": cand_id,
            "base_annual_salary": 90000,
            "currency": "INR",
            "expected_start_date": "2026-12-28",
            "status": "draft",
        },
    )
    assert offer_res.status_code == 201, offer_res.text
    offer_id = offer_res.json()["id"]

    app_offer = await async_client.post(f"{BASE}/offers/{offer_id}/approve")
    assert app_offer.status_code == 200 and app_offer.json()["status"] == "approved"

    send_offer = await async_client.post(f"{BASE}/offers/{offer_id}/send")
    assert send_offer.status_code == 200 and send_offer.json()["status"] == "sent"

    # 5. Accept and onboard candidate -> people.onboarding.joining + closes filled opening
    # Configure minimal onboarding requirements so we can verify completion closing too
    req_cfg = await async_client.put(f"{BASE}/onboarding/requirements", json={"required": ["pan"]})
    assert req_cfg.status_code == 200, req_cfg.text

    onb_res = await async_client.post(
        f"{BASE}/offers/{offer_id}/accept-and-onboard",
        json={"work_email": "maya.lin@example.com", "date_of_joining": "2026-12-28"},
    )
    assert onb_res.status_code == 201, onb_res.text
    new_worker_id = onb_res.json()["id"]

    # Complete required PAN document & verify -> closes onboarding checklist task
    up_doc = await async_client.put(
        f"{BASE}/workers/{new_worker_id}/documents/pan",
        json={"document_number": "ABCDE1234F", "name_on_document": "Maya Lin"},
    )
    assert up_doc.status_code == 200, up_doc.text
    ver_doc = await async_client.post(f"{BASE}/workers/{new_worker_id}/documents/pan/verify")
    assert ver_doc.status_code == 200, ver_doc.text

    rows = (await db_session.execute(select(Outbox).order_by(Outbox.created_at, Outbox.id))).scalars().all()
    upserts = [r.payload for r in rows if r.event_type == UPSERT_EVENT]
    closes = [r.payload for r in rows if r.event_type == CLOSE_EVENT]

    assert any(p["link_key"] == f"people.opening:{req_id}:fill" and p["event_key"] == "people.opening.opened" for p in upserts)
    iv_evt = next(p for p in upserts if p["link_key"] == f"people.interview:{iv_id}:conduct")
    assert iv_evt["event_key"] == "people.interview.scheduled"
    assert iv_evt["assignee_user_id"] == str(interviewer_uid)
    assert datetime.fromisoformat(iv_evt["due_at"]) == iv_time
    assert any(p["link_key"] == f"people.offer:{offer_id}:send" and p["event_key"] == "people.offer.approved" for p in upserts)
    assert any(p["link_key"] == f"people.onboarding:{new_worker_id}:checklist" and p["event_key"] == "people.onboarding.joining" for p in upserts)

    assert any(p["link_key"] == f"people.interview:{iv_id}:conduct" and p["outcome"] == "scorecard_submitted" for p in closes)
    assert any(p["link_key"] == f"people.interview:{iv2_id}:conduct" and p["outcome"] == "cancelled" for p in closes)
    assert any(p["link_key"] == f"people.offer:{offer_id}:send" and p["outcome"] == "offer_sent" for p in closes)
    assert any(p["link_key"] == f"people.opening:{req_id}:fill" and p["outcome"] == "filled" for p in closes)
    assert any(p["link_key"] == f"people.onboarding:{new_worker_id}:checklist" and p["outcome"] == "checklist_done" for p in closes)

    # Test outbox relay retry when Delivery returns 503 then recovers
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    up = False
    delivered = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not up:
            return httpx.Response(503, text="down")
        delivered.append((request.url.path, json.loads(request.content.decode())))
        return httpx.Response(200, json={"created": True, "link_key": "k"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://delivery") as http:
        t0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
        res1 = await relay_pending(factory, http, "tok", now=t0)
        assert res1["deferred"] > 0 and res1["sent"] == 0
        up = True
        res2 = await relay_pending(factory, http, "tok", now=t0 + timedelta(minutes=2))
        assert res2["sent"] == res1["deferred"] and res2["deferred"] == 0


async def test_offer_approve_and_send_require_recruitment_manage_permission(async_client):
    from dependencies import get_actor
    from main import app

    orig = app.dependency_overrides[get_actor]
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Limited",
        is_superuser=False,
        permissions=frozenset(),
    )
    try:
        oid = uuid.uuid4()
        assert (await async_client.post(f"{BASE}/offers/{oid}/approve")).status_code == 403
        assert (await async_client.post(f"{BASE}/offers/{oid}/send")).status_code == 403
    finally:
        app.dependency_overrides[get_actor] = orig
