"""Tests for T5-2: Revenue transactional outbox and Sales automatic task events."""

from datetime import date, datetime, timedelta, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.client import Client
from models.contract import Contract
from models.outbox import Outbox
from services.outbox_tasks import (
    CLOSE_EVENT,
    UPSERT_EVENT,
    enqueue_due_contract_renewals,
    relay_pending,
)
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_quotation_emails import _email, _file, outbox, quotation_files  # noqa: F401
from tests.test_sales_flow import ADDRESS, BASE, CONSENT, _accepted_proposal, _act, _sent_quotation

pytestmark = pytest.mark.asyncio


async def test_sales_lifecycle_enqueues_expected_outbox_events(async_client, db_session, outbox, fake_documents):  # noqa: F811
    # 1. Create assigned lead -> revenue.lead.assigned (call task)
    lead_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "vertical_id": str(uuid.uuid4()),
            "contact_name": "Neha Verma",
            "consent": CONSENT,
            "owner_user_id": str(TEST_USER_ID),
        },
    )
    assert lead_res.status_code == 201, lead_res.text
    lead = lead_res.json()
    lead_id = lead["id"]

    # 2. Log a call with follow_up_on -> closes :call and opens :follow_up:{date}
    fdate = (date.today() + timedelta(days=4)).isoformat()
    call_res = await async_client.post(
        f"{BASE}/leads/{lead_id}/calls",
        json={"summary": "Initial intro", "follow_up_on": fdate},
    )
    assert call_res.status_code == 201, call_res.text
    etag = call_res.headers["ETag"]

    # 3. Qualify lead -> closes :call and :follow_up, creates Opportunity
    qual_res = await async_client.post(
        f"{BASE}/leads/{lead_id}/qualify",
        json={
            "new_client": {
                "name": "Apex Health",
                "legal_name": "Apex Health Pvt Ltd",
                "billing_address": ADDRESS,
                "owner_user_id": str(TEST_USER_ID),
            },
            "opportunity": {
                "name": "Apex CRM",
                "expected_value": {"amount": 50000.0, "currency": "INR"},
                "expected_close_date": "2026-12-31",
            },
        },
        headers={"If-Match": etag},
    )
    assert qual_res.status_code == 200, qual_res.text
    opp = qual_res.json()["opportunity"]
    opp_id = opp["id"]

    # 4. Move opportunity to proposal stage -> revenue.opportunity.proposal
    upd_opp = await async_client.patch(
        f"{BASE}/opportunities/{opp_id}",
        json={"stage": "proposal"},
        headers={"If-Match": f'"{opp["version"]}"'},
    )
    assert upd_opp.status_code == 200, upd_opp.text

    # 5. Send quotation -> closes opportunity :proposal and opens quotation :follow_up
    sent_quote = await _sent_quotation(async_client, opp_id)
    qid = sent_quote["id"]

    # 6. Accept quotation -> closes quotation :follow_up and opens quotation :prepare_contract
    acc_res = await _act(async_client, sent_quote, "accept")
    assert acc_res.status_code == 200, acc_res.text

    # 7. Create contract -> closes :prepare_contract
    contract_res = await async_client.post(
        f"{BASE}/contracts",
        json={
            "quotation_id": qid,
            "contract_type": "retainer",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "payment_terms": [{"seq": 1, "trigger_type": "advance", "percent": 100.0, "due_offset_days": 0}],
        },
    )
    assert contract_res.status_code == 201, contract_res.text
    contract = contract_res.json()
    cid = contract["id"]

    # 8. Send contract email for signature -> queues revenue.contract.sent (:sign)
    email_res = await async_client.post(
        f"{BASE}/contracts/{cid}/emails",
        json=_email(subject="Please sign contract", document_ids=[]),
    )
    assert email_res.status_code == 201, email_res.text

    # 9. Attach signed document -> closes :sign
    signed_doc_id = fake_documents.add_linked("revenue.contract", cid)
    sign_res = await async_client.put(
        f"{BASE}/contracts/{cid}/signed-document",
        json={"document_id": signed_doc_id},
        headers={"If-Match": f'"{contract["version"]}"'},
    )
    assert sign_res.status_code == 200, sign_res.text

    outbox_rows = (await db_session.execute(select(Outbox).order_by(Outbox.created_at, Outbox.id))).scalars().all()
    upserts = [o.payload for o in outbox_rows if o.event_type == UPSERT_EVENT]
    closes = [o.payload for o in outbox_rows if o.event_type == CLOSE_EVENT]

    assert any(p["link_key"] == f"revenue.lead:{lead_id}:call" and p["event_key"] == "revenue.lead.assigned" for p in upserts)
    assert any(p["link_key"] == f"revenue.lead:{lead_id}:follow_up:{fdate}" and p["event_key"] == "revenue.lead.follow_up" for p in upserts)
    assert any(p["link_key"] == f"revenue.opportunity:{opp_id}:proposal" and p["event_key"] == "revenue.opportunity.proposal" for p in upserts)
    assert any(p["link_key"] == f"revenue.quotation:{qid}:follow_up" and p["event_key"] == "revenue.quotation.sent" for p in upserts)
    assert any(p["link_key"] == f"revenue.quotation:{qid}:prepare_contract" and p["event_key"] == "revenue.quotation.accepted" for p in upserts)
    assert any(p["link_key"] == f"revenue.contract:{cid}:sign" and p["event_key"] == "revenue.contract.sent" for p in upserts)

    assert any(p["link_key"] == f"revenue.lead:{lead_id}:call" and p["outcome"] == "activity_logged" for p in closes)
    assert any(p["link_key"] == f"revenue.opportunity:{opp_id}:proposal" and p["outcome"] == "quotation_sent" for p in closes)
    assert any(p["link_key"] == f"revenue.quotation:{qid}:follow_up" and p["outcome"] == "accepted" for p in closes)
    assert any(p["link_key"] == f"revenue.quotation:{qid}:prepare_contract" and p["outcome"] == "contract_created" for p in closes)
    assert any(p["link_key"] == f"revenue.contract:{cid}:sign" and p["outcome"] == "signed" for p in closes)


async def test_outbox_retries_when_delivery_is_down_and_enqueues_renewals(test_engine, db_session):
    client = Client(
        organization_id=TEST_ORG_ID,
        code="CL-REN-1",
        name="Renewal Client",
        legal_name="Renewal Client Ltd",
        client_type="enterprise",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()

    today = date(2026, 12, 1)
    contract = Contract(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        contract_no="CT-REN-1",
        contract_type="annual",
        status="active",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 20),
        total_value=10000,
        currency="INR",
        version=1,
    )
    db_session.add(contract)
    await db_session.commit()

    # Renewal window scan (30 days) -> queues once, second run queues 0
    assert await enqueue_due_contract_renewals(db_session, organization_id=TEST_ORG_ID, today=today) == 1
    await db_session.commit()
    assert await enqueue_due_contract_renewals(db_session, organization_id=TEST_ORG_ID, today=today) == 0

    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    delivery_up = False
    delivered_calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not delivery_up:
            return httpx.Response(503, text="delivery offline")
        import json

        delivered_calls.append((request.url.path, json.loads(request.content.decode())))
        return httpx.Response(200, json={"created": True, "link_key": "x"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://delivery") as http:
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        first_run = await relay_pending(factory, http, "tok", now=t0)
        assert first_run == {"sent": 0, "deferred": 1}

        # Too early -> not retried before backoff
        early_run = await relay_pending(factory, http, "tok", now=t0 + timedelta(seconds=10))
        assert early_run == {"sent": 0, "deferred": 0}

        # Recovery + after backoff -> succeeds cleanly
        delivery_up = True
        retry_run = await relay_pending(factory, http, "tok", now=t0 + timedelta(minutes=2))
        assert retry_run == {"sent": 1, "deferred": 0}

    assert len(delivered_calls) == 1
    assert delivered_calls[0][0] == "/api/delivery/v1/internal/linked-tasks"
    assert delivered_calls[0][1]["event_key"] == "revenue.contract.renewal"
    assert delivered_calls[0][1]["link_key"] == f"revenue.contract:{contract.id}:renewal:2026-12-20"


async def test_lead_disqualify_and_quotation_withdraw_revise_enqueue_close_events(
    async_client, db_session, outbox, fake_documents,  # noqa: F811
):
    lead_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "vertical_id": str(uuid.uuid4()),
            "contact_name": "Disqualified Prospect",
            "consent": CONSENT,
            "owner_user_id": str(TEST_USER_ID),
        },
    )
    assert lead_res.status_code == 201
    lead = lead_res.json()
    disq = await async_client.post(
        f"{BASE}/leads/{lead['id']}/disqualify",
        json={"reason": "no_budget", "note": "Budget frozen"},
        headers={"If-Match": f'"{lead["version"]}"'},
    )
    assert disq.status_code == 200

    # Separate opportunity + quotation sent -> revised -> closes original quote follow-up
    lead2 = (
        await async_client.post(
            f"{BASE}/leads",
            json={
                "vertical_id": str(uuid.uuid4()),
                "contact_name": "Revise Prospect",
                "consent": CONSENT,
                "owner_user_id": str(TEST_USER_ID),
            },
        )
    ).json()
    call2 = await async_client.post(
        f"{BASE}/leads/{lead2['id']}/calls",
        json={"summary": "Intro call"},
    )
    assert call2.status_code == 201
    qual_resp = await async_client.post(
        f"{BASE}/leads/{lead2['id']}/qualify",
        json={
            "new_client": {
                "name": "Revise Client",
                "legal_name": "Revise Client Ltd",
                "billing_address": ADDRESS,
                "owner_user_id": str(TEST_USER_ID),
            },
            "opportunity": {
                "name": "Revise Opp",
                "expected_value": {"amount": 25000.0, "currency": "INR"},
                "expected_close_date": "2026-12-31",
            },
        },
        headers={"If-Match": call2.headers["ETag"]},
    )
    assert qual_resp.status_code == 200, qual_resp.text
    qual = qual_resp.json()
    q_sent = await _sent_quotation(async_client, qual["opportunity"]["id"])
    rev_res = await async_client.post(f"{BASE}/quotations/{q_sent['id']}/revise")
    assert rev_res.status_code == 201, rev_res.text

    rows = (await db_session.execute(select(Outbox).order_by(Outbox.created_at, Outbox.id))).scalars().all()
    closes = [r.payload for r in rows if r.event_type == CLOSE_EVENT]
    assert any(p["link_key"] == f"revenue.lead:{lead['id']}:call" and p["outcome"] == "disqualified" for p in closes)
    assert any(p["link_key"] == f"revenue.quotation:{q_sent['id']}:follow_up" and p["outcome"] == "revised" for p in closes)

