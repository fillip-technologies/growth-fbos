from datetime import date
import uuid

import httpx
import pytest

from finance.fiscal import fiscal_year_of
from tests.conftest import FakeCrm

# The India GST pack's fiscal year runs April to March.
FY = fiscal_year_of(date.today(), "04-01").short_label

pytestmark = pytest.mark.asyncio


def _setup_client_and_offering(crm: FakeCrm) -> tuple[str, str]:
    """A Karnataka company and an 18% service it buys, in the CRM (the fake)."""
    client_id = crm.add_customer(
        "Infosys BPM", legal_name="Infosys BPM Limited", gstin="29AAACI4321A1Z8",
        address={"line1": "Electronics City", "city": "Bengaluru", "state": "Karnataka", "state_code": "29",
                 "postal_code": "560100", "country": "IN"},
    )
    offering_id = crm.add_offering(sac_code="998314", gst_code="18.0")
    return client_id, offering_id


async def test_invoice_lifecycle_and_credit_note(async_client: httpx.AsyncClient, crm: FakeCrm):
    client_id, offering_id = _setup_client_and_offering(crm)

    # 1. Create Draft Invoice (Intra-state: client state 29 == supplier state 29)
    draft_payload = {
        "client_id": client_id,
        "due_date": "2026-10-31",
        "lines": [
            {
                "offering_id": offering_id,
                "description": "App Modernization Sprint 1",
                "sac_code": "998314",
                "quantity": 1,
                "unit_price": {"amount": 100000.0, "currency": "INR"},
                "gst_rate": 18.0,
            }
        ],
        "notes": "Payment due in 15 days",
    }
    create_res = await async_client.post("/api/finance/v1/invoices", json=draft_payload)
    assert create_res.status_code == 201
    inv = create_res.json()
    assert inv["status"] == "draft"
    assert inv["invoice_no"] is None
    assert inv["totals"]["taxable_total"]["amount"] == "100000.00"
    # Intra-state: CGST 9000, SGST 9000, IGST 0 -> Grand Total 118000
    assert inv["totals"]["cgst_total"]["amount"] == "9000.00"
    assert inv["totals"]["sgst_total"]["amount"] == "9000.00"
    assert inv["totals"]["igst_total"]["amount"] == "0.00"
    assert inv["totals"]["grand_total"]["amount"] == "118000.00"
    assert inv["balance_due"]["amount"] == "118000.00"
    invoice_id = inv["id"]
    etag = create_res.headers["ETag"]

    # 2. Issue Invoice (assigns gapless number)
    issue_res = await async_client.post(
        f"/api/finance/v1/invoices/{invoice_id}/issue",
        headers={"If-Match": etag, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert issue_res.status_code == 200
    issued_inv = issue_res.json()
    assert issued_inv["status"] == "issued"
    # Numbered from the organization's series template (core pack: INV/<fiscal year>/<6 digits>).
    assert issued_inv["invoice_no"] == f"INV/{FY}/000001"
    assert issued_inv["client_snapshot"]["legal_name"] == "Infosys BPM Limited"
    assert issued_inv["client_snapshot"]["gstin"] == "29AAACI4321A1Z8"

    # 3. Get Invoice PDF
    pdf_res = await async_client.get(f"/api/finance/v1/invoices/{invoice_id}/pdf")
    assert pdf_res.status_code == 200, pdf_res.text
    assert pdf_res.headers["content-type"] == "application/pdf"
    assert pdf_res.content.startswith(b"%PDF")
    assert f"Tax invoice INV-{FY}-000001.pdf" in pdf_res.headers["content-disposition"]

    # 4. Issue Credit Note (full reversal)
    cn_res = await async_client.post(
        f"/api/finance/v1/invoices/{invoice_id}/credit-notes",
        json={"reason": "cancellation", "note": "Order cancelled by client"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert cn_res.status_code == 201
    cn_data = cn_res.json()
    assert cn_data["doc_type"] == "credit_note"
    assert cn_data["invoice_no"] == f"CN/{FY}/000001"
    assert cn_data["original_invoice_id"] == invoice_id
    assert cn_data["totals"]["grand_total"]["amount"] == "118000.00"

    # A full credit note cancels the invoice: nothing is owed, but it was never paid.
    orig_inv = await async_client.get(f"/api/finance/v1/invoices/{invoice_id}")
    assert orig_inv.json()["balance_due"]["amount"] == "0.00"
    assert orig_inv.json()["credited_amount"]["amount"] == "118000.00"
    assert orig_inv.json()["status"] == "cancelled"


async def test_payment_and_allocation(async_client: httpx.AsyncClient, crm: FakeCrm):
    client_id, offering_id = _setup_client_and_offering(crm)

    # 1. Create and Issue Invoice for 118,000 INR
    inv_payload = {
        "client_id": client_id,
        "due_date": "2026-10-15",
        "lines": [
            {
                "offering_id": offering_id,
                "description": "Module delivery",
                "sac_code": "998314",
                "quantity": 1,
                "unit_price": {"amount": 100000.0, "currency": "INR"},
                "gst_rate": 18.0,
            }
        ],
    }
    inv_res = await async_client.post("/api/finance/v1/invoices", json=inv_payload)
    invoice_id = inv_res.json()["id"]
    issue_res = await async_client.post(
        f"/api/finance/v1/invoices/{invoice_id}/issue",
        headers={"If-Match": inv_res.headers["ETag"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert issue_res.status_code == 200

    # 2. Record Payment with partial allocation (50,000 INR)
    payment_payload = {
        "client_id": client_id,
        "received_on": "2026-09-22",
        "amount": {"amount": 118000.0, "currency": "INR"},
        "method": "bank_transfer",
        "bank_reference": "UTR1234567890",
        "allocations": [
            {
                "invoice_id": invoice_id,
                "amount": {"amount": 50000.0, "currency": "INR"},
            }
        ],
    }
    pay_res = await async_client.post(
        "/api/finance/v1/payments",
        json=payment_payload,
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert pay_res.status_code == 201
    pay_data = pay_res.json()
    assert pay_data["code"].startswith("RC-")
    assert pay_data["unallocated_amount"]["amount"] == "68000.00"
    assert len(pay_data["allocations"]) == 1
    payment_id = pay_data["id"]

    # Check invoice partially paid
    inv_check = await async_client.get(f"/api/finance/v1/invoices/{invoice_id}")
    assert inv_check.json()["status"] == "partially_paid"
    assert inv_check.json()["balance_due"]["amount"] == "68000.00"
    assert inv_check.json()["amount_settled"]["amount"] == "50000.00"

    # 3. Allocate the remaining 68,000 INR
    alloc_batch = {
        "allocations": [
            {
                "invoice_id": invoice_id,
                "amount": {"amount": 68000.0, "currency": "INR"},
            }
        ]
    }
    alloc_res = await async_client.post(
        f"/api/finance/v1/payments/{payment_id}/allocations",
        json=alloc_batch,
        headers={"If-Match": pay_res.headers["ETag"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert alloc_res.status_code == 200
    assert alloc_res.json()["unallocated_amount"]["amount"] == "0.00"

    # Check invoice fully settled
    inv_settled = await async_client.get(f"/api/finance/v1/invoices/{invoice_id}")
    assert inv_settled.json()["status"] == "paid"
    assert inv_settled.json()["balance_due"]["amount"] == "0.00"


async def test_collections_and_razorpay_webhook(async_client: httpx.AsyncClient, crm: FakeCrm, monkeypatch):
    import hashlib
    import hmac
    import json
    from cryptography.fernet import Fernet
    from config import settings
    from services import crypto

    client_id, _ = _setup_client_and_offering(crm)
    monkeypatch.setattr(settings, "field_encryption_key", Fernet.generate_key().decode("ascii"))
    crypto._fernet_for.cache_clear()

    # Configure Razorpay for the test organization
    wh_secret = "whsec_cluster3_test"
    cfg = await async_client.put(
        "/api/finance/v1/billing-settings/razorpay",
        json={
            "enabled": True,
            "key_id": "rzp_test_cluster3",
            "key_secret": "key_secret_cluster3",
            "webhook_secret": wh_secret,
        },
    )
    assert cfg.status_code == 200, cfg.text
    company_key = cfg.json()["company_key"]

    # 1. Test Razorpay Webhook (signed on exact raw body)
    webhook_event = {
        "event": "payment.captured",
        "id": f"evt_{str(uuid.uuid4())[:12]}",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_123456",
                    "amount": 500000,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(webhook_event).encode("utf-8")
    sig = hmac.new(wh_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    wh_res = await async_client.post(
        f"/api/finance/v1/webhooks/razorpay/{company_key}",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Event-Id": webhook_event["id"],
            "X-Razorpay-Signature": sig,
        },
    )
    assert wh_res.status_code == 200, wh_res.text
    assert wh_res.json()["status"] == "received"

    # Redelivery (idempotency)
    wh_redelivery = await async_client.post(
        f"/api/finance/v1/webhooks/razorpay/{company_key}",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Event-Id": webhook_event["id"],
            "X-Razorpay-Signature": sig,
        },
    )
    assert wh_redelivery.status_code == 200, wh_redelivery.text
    assert wh_redelivery.json()["status"] == "received"

    # Legacy unscoped URL refuses unsigned calls with 400
    legacy = await async_client.post(
        "/api/finance/v1/webhooks/razorpay",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert legacy.status_code == 400

    # 2. Test List Invoices
    inv_list = await async_client.get(f"/api/finance/v1/invoices?client_id={client_id}")
    assert inv_list.status_code == 200
    assert isinstance(inv_list.json()["data"], list)

    # 3. Test List Payments
    pay_list = await async_client.get(f"/api/finance/v1/payments?client_id={client_id}")
    assert pay_list.status_code == 200
    assert isinstance(pay_list.json()["data"], list)

    # 4. Test List Collection Cases
    case_list = await async_client.get(f"/api/finance/v1/collection-cases?client_id={client_id}")
    assert case_list.status_code == 200
    assert isinstance(case_list.json()["data"], list)


async def test_issue_invoice_back_dated(async_client: httpx.AsyncClient, crm: FakeCrm):
    client_id, offering_id = _setup_client_and_offering(crm)
    draft_payload = {
        "client_id": client_id,
        "lines": [
            {
                "offering_id": offering_id,
                "description": "Migrated invoice",
                "quantity": 1,
                "unit_price": {"amount": 1000.0, "currency": "INR"},
            }
        ],
    }
    create_res = await async_client.post("/api/finance/v1/invoices", json=draft_payload)
    assert create_res.status_code == 201
    invoice_id = create_res.json()["id"]

    issue_res = await async_client.post(
        f"/api/finance/v1/invoices/{invoice_id}/issue",
        json={"issue_date": "2025-03-10"},
        headers={"If-Match": create_res.headers["ETag"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert issue_res.status_code == 200
    assert issue_res.json()["issue_date"] == "2025-03-10"
