"""Razorpay Payment Links for open invoices (Money plan phase 7, steps 7.4 & 7.4R)."""
from decimal import Decimal
import json
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import settings
from dependencies import get_razorpay_client
from main import app
from models.invoice import Invoice
from models.outbox import Outbox
from models.payment_link import PaymentLink
from services import crypto, outbox_worker, payment_links
from services.razorpay_client import RazorpayClient
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, key, pay

pytestmark = pytest.mark.asyncio


@pytest.fixture
def enc_key(monkeypatch):
    key_val = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "field_encryption_key", key_val)
    crypto._fernet_for.cache_clear()
    return key_val


@pytest.fixture
def fake_rzp():
    calls: list[tuple[str, str, dict | None]] = []
    state = {"seq": 0, "fail_create": None, "fail_cancel": None, "cancel_status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/v1/payment_links":
            if state["fail_create"] is not None:
                if isinstance(state["fail_create"], Exception):
                    raise state["fail_create"]
                return httpx.Response(state["fail_create"], json={"error": {"description": "Bad amount"}})
            state["seq"] += 1
            n = state["seq"]
            return httpx.Response(
                200,
                json={"id": f"plink_{n}", "short_url": f"https://rzp.io/i/link{n}", "status": "created"},
            )
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            if state["fail_cancel"] is not None:
                if isinstance(state["fail_cancel"], Exception):
                    raise state["fail_cancel"]
                return httpx.Response(state["fail_cancel"], json={"error": {"description": "Gateway error"}})
            return httpx.Response(state["cancel_status"], json={"id": request.url.path.split("/")[-2], "status": "cancelled"})
        return httpx.Response(404)

    http = httpx.AsyncClient(base_url="https://api.razorpay.com", transport=httpx.MockTransport(handler))
    client = RazorpayClient(http)
    app.dependency_overrides[get_razorpay_client] = lambda: client
    yield calls, state, client
    app.dependency_overrides.pop(get_razorpay_client, None)


async def _enable_rzp(client: httpx.AsyncClient):
    res = await client.put(
        f"{BASE}/billing-settings/razorpay",
        json={"enabled": True, "key_id": "rzp_test_pl", "key_secret": "sec_pl", "webhook_secret": "whsec_pl"},
    )
    assert res.status_code == 200, res.text


async def _cancel_outbox_rows(db_session):
    return list(
        (
            await db_session.execute(
                select(Outbox)
                .where(Outbox.event_type == outbox_worker.RAZORPAY_PAYMENT_LINK_CANCEL)
                .order_by(Outbox.created_at.asc())
            )
        ).scalars().all()
    )


async def test_payment_link_lifecycle_reuse_tds_and_cross_org(async_client, db_session, crm: FakeCrm, enc_key, fake_rzp):
    calls, _, _ = fake_rzp
    cust_id = customer(crm, name="Link Co")
    d = await draft(async_client, cust_id)

    refused_draft = await async_client.post(f"{BASE}/invoices/{d['id']}/payment-link")
    assert refused_draft.status_code == 409
    assert refused_draft.json()["detail"]["code"] == "PAYMENT_LINK_NOT_ALLOWED"

    issued = await issue(async_client, d)
    unconfigured = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert unconfigured.status_code == 409
    assert unconfigured.json()["detail"]["code"] == "GATEWAY_NOT_CONFIGURED"

    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")).json() is None

    await _enable_rzp(async_client)
    inv_row = await db_session.get(Invoice, uuid.UUID(issued["id"]))
    inv_row.expected_withholding = Decimal("100.00")
    await db_session.commit()

    created = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert created.status_code == 200, created.text
    link = created.json()
    assert link["provider_link_id"] == "plink_1"
    assert link["short_url"] == "https://rzp.io/i/link1"
    assert link["amount"] == "1080.00"
    assert link["status"] == "active"
    assert len(link["reference_id"]) <= 40

    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/v1/payment_links")
    assert body["amount"] == 108000
    assert body["currency"] == "INR"
    assert body["accept_partial"] is False
    assert body["notify"] == {"sms": False, "email": False}
    assert body["notes"]["invoice_id"] == issued["id"]

    # P7R.9: second call reuses the first active link (no second create call).
    reused = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert reused.status_code == 200
    assert reused.json()["provider_link_id"] == "plink_1"
    assert len(calls) == 1

    got = await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert got.status_code == 200 and got.json()["id"] == link["id"]

    other_headers = {"X-Organization-Id": str(OTHER_ORG_ID)}
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404
    assert (await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404
    assert (await async_client.delete(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404


async def test_manual_cancel_failure_keeps_active_and_400_marks_not_cancellable(async_client, crm: FakeCrm, enc_key, fake_rzp):
    _, state, _ = fake_rzp
    await _enable_rzp(async_client)
    inv1 = await issue(async_client, await draft(async_client, customer(crm, name="Cancel Co")))
    await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")

    # Gateway failure on manual cancel -> 502 and link stays active.
    state["fail_cancel"] = httpx.ReadTimeout("timeout")
    failed = await async_client.delete(f"{BASE}/invoices/{inv1['id']}/payment-link")
    assert failed.status_code == 502
    assert (await async_client.get(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()["status"] == "active"

    # Successful manual cancel -> cancelled with manual_cancel reason.
    state["fail_cancel"] = None
    cancelled = await async_client.delete(f"{BASE}/invoices/{inv1['id']}/payment-link")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancel_reason"] == "manual_cancel"
    assert (await async_client.get(f"{BASE}/invoices/{inv1['id']}/payment-link")).json() is None
    assert (await async_client.delete(f"{BASE}/invoices/{inv1['id']}/payment-link")).status_code == 404

    # P7R.10: Razorpay refuses cancel (400) -> marked "not cancellable at gateway".
    inv2 = await issue(async_client, await draft(async_client, customer(crm, name="Already Paid Co")))
    await async_client.post(f"{BASE}/invoices/{inv2['id']}/payment-link")
    state["cancel_status"] = 400
    refused = await async_client.delete(f"{BASE}/invoices/{inv2['id']}/payment-link")
    assert refused.status_code == 200
    assert refused.json()["cancel_reason"] == payment_links.NOT_CANCELLABLE_REASON


async def test_auto_cancel_queues_outbox_never_calls_razorpay_in_transaction_and_retries(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.8 & P7R.10: accounting saves queue outbox cancels without calling Razorpay; relay handles
    retries on transient errors and marks 400 refused cancels as 'not cancellable at gateway'."""
    calls, state, rzp_client = fake_rzp
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    await _enable_rzp(async_client)
    cust_id = customer(crm, name="Outbox Co")

    # 1. Partial payment cancels locally and queues outbox — zero cancel calls yet!
    inv1 = await issue(async_client, await draft(async_client, cust_id))
    assert (await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()["amount"] == "1180.00"
    calls.clear()
    await pay(async_client, cust_id, 400.0, inv1["id"])
    assert (await async_client.get(f"{BASE}/invoices/{inv1['id']}/payment-link")).json() is None
    assert calls == []
    outbox_rows = await _cancel_outbox_rows(db_session)
    assert len(outbox_rows) == 1
    assert outbox_rows[0].payload["provider_link_id"] == "plink_1"
    assert outbox_rows[0].published_at is None

    # Relay retries when Razorpay is down (deferred), then succeeds on retry.
    state["fail_cancel"] = httpx.ConnectError("down")
    counts1 = await outbox_worker.relay_pending(factory, {}, "", razorpay_client=rzp_client)
    assert counts1 == {"sent": 0, "deferred": 1, "parked": 0}
    await db_session.refresh(outbox_rows[0])
    assert outbox_rows[0].published_at is None and outbox_rows[0].attempts == 1

    state["fail_cancel"] = None
    counts2 = await outbox_worker.relay_pending(
        factory, {}, "", now=outbox_rows[0].next_attempt_at, razorpay_client=rzp_client
    )
    assert counts2 == {"sent": 1, "deferred": 0, "parked": 0}
    assert any(path == "/v1/payment_links/plink_1/cancel" for _, path, _ in calls)

    # 2. Credit note with Razorpay down commits immediately and leaves one outbox row.
    inv2 = await issue(async_client, await draft(async_client, cust_id))
    await async_client.post(f"{BASE}/invoices/{inv2['id']}/payment-link")
    calls.clear()
    state["fail_cancel"] = httpx.ConnectError("down")
    cn = await async_client.post(
        f"{BASE}/invoices/{inv2['id']}/credit-notes",
        json={"reason": "cancellation", "note": "cancel"},
        headers=key(),
    )
    assert cn.status_code == 201, cn.text
    assert calls == []
    assert (await async_client.get(f"{BASE}/invoices/{inv2['id']}/payment-link")).json() is None
    db_session.expire_all()
    pending = [r for r in await _cancel_outbox_rows(db_session) if r.published_at is None]
    assert len(pending) == 1 and pending[0].payload["provider_link_id"] == "plink_2"

    # P7R.10: relay gets 400 from Razorpay -> marks outbox sent (final) and link reason updated.
    state["fail_cancel"] = None
    state["cancel_status"] = 400
    counts3 = await outbox_worker.relay_pending(factory, {}, "", razorpay_client=rzp_client)
    assert counts3 == {"sent": 1, "deferred": 0, "parked": 0}
    state["cancel_status"] = 200
    db_session.expire_all()
    plink2 = (await db_session.execute(select(PaymentLink).where(PaymentLink.provider_link_id == "plink_2"))).scalars().first()
    assert plink2.status == "cancelled"
    assert plink2.cancel_reason == payment_links.NOT_CANCELLABLE_REASON

    # 3. Write-off also queues outbox without calling Razorpay inline.
    inv3 = await issue(async_client, await draft(async_client, cust_id))
    await async_client.post(f"{BASE}/invoices/{inv3['id']}/payment-link")
    calls.clear()
    wo = await async_client.post(
        f"{BASE}/invoices/{inv3['id']}/write-offs",
        headers={**key(), "If-Match": f'"{inv3["version"]}"'},
        json={"amount": {"amount": 100.0, "currency": "INR"}, "reason": "Small rounding difference"},
    )
    assert wo.status_code == 201, wo.text
    assert calls == []
    db_session.expire_all()
    pending_after_wo = [r for r in await _cancel_outbox_rows(db_session) if r.published_at is None]
    assert len(pending_after_wo) == 1 and pending_after_wo[0].payload["provider_link_id"] == "plink_3"


async def test_rolled_back_cancel_leaves_link_active_and_no_outbox_or_remote_call(
    async_client, test_engine, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.8: rolling back a transaction undoes both link cancel and outbox row; Razorpay never called."""
    calls, _, _ = fake_rzp
    await _enable_rzp(async_client)
    inv = await issue(async_client, await draft(async_client, customer(crm, name="Rollback Co")))
    created = (await async_client.post(f"{BASE}/invoices/{inv['id']}/payment-link")).json()
    calls.clear()

    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as tx:
        count = await payment_links.cancel_for_balance_change(tx, TEST_ORG_ID, uuid.UUID(inv["id"]), reason="test_rb")
        assert count == 1
        await tx.rollback()

    assert calls == []
    async with factory() as check:
        row = await check.get(PaymentLink, uuid.UUID(created["id"]))
        assert row.status == "active" and row.cancelled_at is None
        outbox_rows = (
            await check.execute(select(Outbox).where(Outbox.event_type == outbox_worker.RAZORPAY_PAYMENT_LINK_CANCEL))
        ).scalars().all()
        assert outbox_rows == []
