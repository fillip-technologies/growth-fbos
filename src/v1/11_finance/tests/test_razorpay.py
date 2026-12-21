"""Razorpay / payment gateway tests (step 3.8, P3-g & P3-h)."""
import uuid

import pytest

from tests.conftest import ADDRESS, BASE

pytestmark = pytest.mark.asyncio


async def _make_account(admin, kind: str, name: str) -> dict:
    res = await admin.post(f"{BASE}/banking/accounts", json={"kind": kind, "name": name})
    assert res.status_code == 201, res.text
    return res.json()


async def _import_lines(admin, account_id: str, rows: list[dict]) -> tuple[dict, dict[str, dict]]:
    mapping = {"date": "D", "description": "N", "reference": "R", "debit": "Dr", "credit": "Cr"}
    imp = (
        await admin.post(
            f"{BASE}/banking/accounts/{account_id}/imports",
            json={"file_name": f"{account_id[:8]}.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    chk = await admin.post(
        f"{BASE}/banking/imports/{imp}/rows",
        json={"rows": [{"row_no": i + 1, "values": r} for i, r in enumerate(rows)]},
    )
    assert chk.status_code == 200, chk.text
    summary = chk.json()["bank_import"]
    run = await admin.post(f"{BASE}/banking/imports/{imp}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text
    txns = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": account_id})).json()["data"]
    return summary, {t["reference"]: t for t in txns}


async def test_razorpay_full_settlement_flow_and_reimport_idempotency(async_client, crm):
    """
    One payment of 1,180 with fee 23.60 incl. GST 3.60, settled 1,156.40:
    - gateway account ends at 0.00
    - bank +1,156.40
    - bank charges 20.00
    - GST input credit (to classify) 3.60
    - trade receivables settled (0.00)
    - re-importing the same settlement file adds nothing.
    """
    admin = async_client
    bank = await _make_account(admin, "bank", "HDFC Bank")
    rzp = await _make_account(admin, "gateway", "Razorpay")
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}
    cust = crm.add_customer("Acme Online", address=ADDRESS)

    # Issue a Rs 1,180 tax invoice (Rs 1,000 + 18% GST).
    draft = await admin.post(
        f"{BASE}/invoices",
        json={
            "client_id": cust,
            "currency": "INR",
            "lines": [{"description": "SaaS subscription", "unit_price": {"amount": 1000.0, "currency": "INR"}, "gst_rate": 18.0}],
        },
    )
    assert draft.status_code == 201, draft.text
    inv = await admin.post(
        f"{BASE}/invoices/{draft.json()['id']}/issue",
        headers={"If-Match": draft.headers["ETag"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert inv.status_code == 200, inv.text
    inv_id = inv.json()["id"]

    # Record payment with method="gateway" and NO received_in_account_id -> P3-h auto-routes to Razorpay!
    pay_res = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": cust,
            "received_on": "2026-10-05",
            "amount": {"amount": 1180, "currency": "INR"},
            "method": "gateway",
            "gateway": "razorpay",
            "gateway_payment_id": "pay_RZP123",
            "allocations": [{"invoice_id": inv_id, "amount": {"amount": 1180, "currency": "INR"}}],
        },
    )
    assert pay_res.status_code == 201, pay_res.text
    pay = pay_res.json()
    assert pay["received_in_account_id"] == rzp["ledger_account_id"]
    assert pay["warnings"] == []

    # Import Razorpay settlement report rows (generic mapping).
    rzp_rows = [
        {"date": "2026-10-05", "description": "Razorpay payment pay_RZP123", "reference": "pay_RZP123", "debit": "", "credit": "1180.00"},
        {"date": "2026-10-06", "description": "Razorpay fee + GST", "reference": "fee_RZP123", "debit": "23.60", "credit": ""},
        {"date": "2026-10-07", "description": "Settlement to HDFC", "reference": "setl_RZP123", "debit": "1156.40", "credit": ""},
    ]
    _, rzp_lines = await _import_lines(admin, rzp["id"], rzp_rows)

    # 1. Payment line suggestion matches by gateway_payment_id!
    sugs = (await admin.get(f"{BASE}/banking/transactions/{rzp_lines['pay_RZP123']['id']}/suggestions")).json()["data"]
    assert sugs and sugs[0]["record_type"] == "payment" and sugs[0]["record_id"] == pay["id"]
    assert "reference matches" in sugs[0]["reason"]
    m_pay = await admin.put(
        f"{BASE}/banking/transactions/{rzp_lines['pay_RZP123']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": pay["id"], "amount": "1180.00"}]},
    )
    assert m_pay.status_code == 200, m_pay.text

    # 2. Fee line split: 20.00 -> bank charges (5190), 3.60 -> GST input to classify (1209) (P3-k).
    cat_fee = await admin.put(
        f"{BASE}/banking/transactions/{rzp_lines['fee_RZP123']['id']}/categorize",
        headers={"If-Match": '"1"'},
        json={
            "splits": [
                {"ledger_account_id": accts["expense_bank_charges"]["id"], "amount": "20.00", "memo": "Gateway fee"},
                {"ledger_account_id": accts["gst_input_unclassified"]["id"], "amount": "3.60", "memo": "GST on fee"},
            ]
        },
    )
    assert cat_fee.status_code == 200, cat_fee.text

    # 3. Settlement line -> transfer to HDFC bank.
    tr_res = await admin.post(
        f"{BASE}/banking/transactions/{rzp_lines['setl_RZP123']['id']}/transfer",
        headers={"If-Match": '"1"'},
        json={"other_account_id": bank["ledger_account_id"]},
    )
    assert tr_res.status_code == 201, tr_res.text
    tr_id = tr_res.json()["matches"][0]["record_id"]

    # Import HDFC bank statement deposit -> matches transfer FIRST.
    _, bank_lines = await _import_lines(
        admin,
        bank["id"],
        [{"date": "2026-10-07", "description": "RAZORPAY SETTLEMENT", "reference": "setl_RZP123", "debit": "", "credit": "1156.40"}],
    )
    bank_sugs = (await admin.get(f"{BASE}/banking/transactions/{bank_lines['setl_RZP123']['id']}/suggestions")).json()["data"]
    assert bank_sugs and bank_sugs[0]["record_type"] == "transfer" and bank_sugs[0]["record_id"] == tr_id
    m_bank = await admin.put(
        f"{BASE}/banking/transactions/{bank_lines['setl_RZP123']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "transfer", "record_id": tr_id, "amount": "1156.40"}]},
    )
    assert m_bank.status_code == 200, m_bank.text

    # Final ledger balances match plan exact numbers!
    assert (await admin.get(f"{BASE}/banking/accounts/{rzp['id']}")).json()["books_balance"] == "0.00"
    assert (await admin.get(f"{BASE}/banking/accounts/{bank['id']}")).json()["books_balance"] == "1156.40"
    assert (await admin.get(f"{BASE}/ledger-accounts/{accts['expense_bank_charges']['id']}")).json()["balance"] == "20.00"
    assert (await admin.get(f"{BASE}/ledger-accounts/{accts['gst_input_unclassified']['id']}")).json()["balance"] == "3.60"
    assert (await admin.get(f"{BASE}/ledger-accounts/{accts['receivables']['id']}")).json()["balance"] == "0.00"

    tb = (await admin.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]

    # Re-importing the exact same settlement file adds nothing.
    re_summary, _ = await _import_lines(admin, rzp["id"], rzp_rows)
    assert re_summary["rows_new"] == 0 and re_summary["rows_duplicate"] == 3


async def test_gateway_charges_warning_and_multiple_gateway_accounts_fallback(admin, crm):
    rzp = await _make_account(admin, "gateway", "Razorpay")
    cust = crm.add_customer("Warn Co")

    # Single active gateway account + charges > 0 -> auto-routes to Razorpay AND returns warning!
    p1 = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": cust,
            "received_on": "2026-10-10",
            "amount": {"amount": 1000, "currency": "INR"},
            "method": "gateway",
            "charges": {"amount": 20, "currency": "INR"},
            "gateway_payment_id": "pay_WARN1",
        },
    )
    assert p1.status_code == 201, p1.text
    assert p1.json()["received_in_account_id"] == rzp["ledger_account_id"]
    assert p1.json()["warnings"] == ["charges_with_gateway_account"]

    # Adding a second custom gateway account makes auto-route ambiguous -> falls back to None (default).
    await _make_account(admin, "gateway", "Stripe")
    p2 = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": cust,
            "received_on": "2026-10-11",
            "amount": {"amount": 500, "currency": "INR"},
            "method": "gateway",
            "charges": {"amount": 10, "currency": "INR"},
        },
    )
    assert p2.status_code == 201, p2.text
    assert p2.json()["received_in_account_id"] is None
    assert p2.json()["warnings"] == []


async def test_r5_2_template_gateway_fallback_and_r5_3_charges_validation(admin, crm):
    cust = crm.add_customer("Template GW Co")

    # R5.2: no custom gateway accounts -> routes to template 1020 (Payment gateway balance).
    p_tpl = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": cust,
            "received_on": "2026-10-08",
            "amount": {"amount": 800, "currency": "INR"},
            "method": "gateway",
        },
    )
    assert p_tpl.status_code == 201, p_tpl.text
    accts = {a["code"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"]}
    assert p_tpl.json()["received_in_account_id"] == accts["1020"]["id"]

    # Adding one custom gateway account prefers it over template 1020.
    rzp = await _make_account(admin, "gateway", "Razorpay Live")
    p_one = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": cust,
            "received_on": "2026-10-09",
            "amount": {"amount": 800, "currency": "INR"},
            "method": "gateway",
        },
    )
    assert p_one.status_code == 201, p_one.text
    assert p_one.json()["received_in_account_id"] == rzp["ledger_account_id"]

    # R5.3: negative charges, charges >= amount, and currency mismatch return 422 on field `charges`.
    for bad_charges in (
        {"amount": -5, "currency": "INR"},
        {"amount": 1000, "currency": "INR"},
        {"amount": 1500, "currency": "INR"},
        {"amount": 10, "currency": "USD"},
    ):
        bad = await admin.post(
            f"{BASE}/payments",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "client_id": cust,
                "received_on": "2026-10-10",
                "amount": {"amount": 1000, "currency": "INR"},
                "method": "gateway",
                "charges": bad_charges,
            },
        )
        assert bad.status_code == 422, f"expected 422 for {bad_charges}: {bad.text}"
        detail = bad.json()["detail"]
        assert detail["code"] == "VALIDATION_ERROR"
        assert detail["details"][0]["field"] == "charges"
