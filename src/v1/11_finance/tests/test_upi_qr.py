"""Company UPI ID setting and QR codes on INR invoice & statement PDFs (Money plan step 7.3)."""
from decimal import Decimal
from urllib.parse import parse_qs, urlparse
import uuid

import httpx
import pytest

from models.invoice import Invoice
from services import pdf_render, upi
from tests.conftest import BASE, FakeCrm
from tests.test_finance_flow import customer, draft, issue, key, pay

pytestmark = pytest.mark.asyncio


async def _set_upi(client: httpx.AsyncClient, upi_id: str | None, payee_name: str | None = "Fillip Tech"):
    current = await client.get(f"{BASE}/billing-settings")
    assert current.status_code == 200, current.text
    return await client.patch(
        f"{BASE}/billing-settings",
        headers={"If-Match": current.headers["ETag"]},
        json={"upi_id": upi_id, "upi_payee_name": payee_name},
    )


async def test_build_upi_uri_formats_inr_and_skips_invalid_cases():
    uri = upi.build_upi_uri(
        "fillip@icici",
        "Fillip Technologies",
        Decimal("1180.5"),
        "INR",
        note="Invoice INV/26/001",
    )
    assert uri is not None and uri.startswith("upi://pay?")
    # P7R.7: keep `@` literal in UPI ID, use `%20` for spaces, and omit `tr`.
    assert "pa=fillip@icici" in uri
    assert "%40" not in uri
    assert "Fillip%20Technologies" in uri
    assert "+" not in uri
    assert "tr=" not in uri
    parsed = parse_qs(urlparse(uri).query)
    assert parsed["pa"] == ["fillip@icici"]
    assert parsed["pn"] == ["Fillip Technologies"]
    assert parsed["am"] == ["1180.50"]
    assert parsed["cu"] == ["INR"]
    assert parsed["tn"] == ["Invoice INV/26/001"]
    assert "tr" not in parsed

    # Non-INR, zero/negative, and blank UPI ID all return None.
    assert upi.build_upi_uri("fillip@icici", "Fillip", Decimal("100.00"), "USD") is None
    assert upi.build_upi_uri("fillip@icici", "Fillip", Decimal("0.00"), "INR") is None
    assert upi.build_upi_uri("fillip@icici", "Fillip", Decimal("-10.00"), "INR") is None
    assert upi.build_upi_uri("", "Fillip", Decimal("100.00"), "INR") is None
    assert upi.build_upi_uri(None, "Fillip", Decimal("100.00"), "INR") is None


async def test_upi_id_setting_validation_and_clear(async_client: httpx.AsyncClient):
    # Invalid UPI ID rejected with 422.
    bad = await _set_upi(async_client, "not-a-upi-id")
    assert bad.status_code == 422
    assert bad.json()["detail"]["details"][0]["field"] == "upi_id"

    # Valid UPI ID saved and returned.
    saved = await _set_upi(async_client, "  billing@okhdfcbank  ", "  Fillip Technologies  ")
    assert saved.status_code == 200, saved.text
    assert saved.json()["upi_id"] == "billing@okhdfcbank"
    assert saved.json()["upi_payee_name"] == "Fillip Technologies"

    # Empty string clears UPI ID.
    cleared = await _set_upi(async_client, "", "")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["upi_id"] is None
    assert cleared.json()["upi_payee_name"] is None


async def test_invoice_pdf_includes_upi_qr_for_open_inr_and_skips_paid_draft_and_usd(
    async_client: httpx.AsyncClient, db_session, crm: FakeCrm, monkeypatch
):
    captured_html: list[str] = []
    real_invoice_html = pdf_render.invoice_html
    monkeypatch.setattr(
        pdf_render, "invoice_html", lambda *args, **kwargs: (captured_html.append(real_invoice_html(*args, **kwargs)) or captured_html[-1])
    )

    assert (await _set_upi(async_client, "billing@icici", "Fillip Tech")).status_code == 200
    cust_id = customer(crm, name="QR Co")

    # 1. Draft invoice -> NO QR.
    d = await draft(async_client, cust_id)
    assert (await async_client.get(f"{BASE}/invoices/{d['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" not in captured_html[-1]

    # 2. Issued INR invoice -> QR for full balance due (₹1,180.00).
    issued = await issue(async_client, d)
    res = await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")
    assert res.status_code == 200 and res.content.startswith(b"%PDF")
    assert "data:image/svg+xml" in captured_html[-1]
    assert "Scan to pay via UPI" in captured_html[-1]
    assert "billing@icici" in captured_html[-1]
    assert "₹1,180.00" in captured_html[-1]

    # 3. Partial payment -> QR updates to remaining balance due (₹780.00).
    await pay(async_client, cust_id, 400.0, issued["id"])
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" in captured_html[-1]
    assert "₹780.00" in captured_html[-1]

    # 4. Credit note -> NO QR.
    cn_res = await async_client.post(
        f"{BASE}/invoices/{issued['id']}/credit-notes",
        json={
            "reason": "price_correction",
            "lines": [{"description": "Adj", "quantity": 1, "unit_price": {"amount": 100.0, "currency": "INR"}, "gst_rate": 18.0}],
        },
        headers=key(),
    )
    assert cn_res.status_code == 201
    assert (await async_client.get(f"{BASE}/invoices/{cn_res.json()['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" not in captured_html[-1]

    # 5. Fully paid invoice -> NO QR.
    rem = float((await async_client.get(f"{BASE}/invoices/{issued['id']}")).json()["balance_due"]["amount"])
    await pay(async_client, cust_id, rem, issued["id"])
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" not in captured_html[-1]

    # 6. Non-INR (USD) issued invoice -> NO QR.
    usd_draft = await async_client.post(
        f"{BASE}/invoices",
        json={"client_id": cust_id, "lines": [{"description": "Export", "unit_price": {"amount": 500.0, "currency": "USD"}}]},
    )
    assert usd_draft.status_code == 201, usd_draft.text
    usd_issued = await issue(async_client, usd_draft.json())
    row = await db_session.get(Invoice, uuid.UUID(usd_issued["id"]))
    row.currency = "USD"
    await db_session.commit()
    assert (await async_client.get(f"{BASE}/invoices/{usd_issued['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" not in captured_html[-1]


async def test_statement_pdf_includes_upi_qr_only_for_positive_inr_balance(
    async_client: httpx.AsyncClient, crm: FakeCrm, monkeypatch
):
    captured_html: list[str] = []
    real_statement_html = pdf_render.statement_html
    monkeypatch.setattr(
        pdf_render, "statement_html", lambda *args, **kwargs: (captured_html.append(real_statement_html(*args, **kwargs)) or captured_html[-1])
    )

    assert (await _set_upi(async_client, "billing@icici", "Fillip Tech")).status_code == 200
    cust_id = customer(crm, name="Stmt QR Co")

    # Zero balance -> NO QR.
    res_zero = await async_client.get(f"{BASE}/customers/{cust_id}/statement.pdf")
    assert res_zero.status_code == 200 and res_zero.content.startswith(b"%PDF")
    assert "data:image/svg+xml" not in captured_html[-1]

    # Positive INR closing balance -> QR present with exact closing balance.
    await issue(async_client, await draft(async_client, cust_id))
    res_due = await async_client.get(f"{BASE}/customers/{cust_id}/statement.pdf")
    assert res_due.status_code == 200 and res_due.content.startswith(b"%PDF")
    assert "data:image/svg+xml" in captured_html[-1]
    assert "billing@icici" in captured_html[-1]
    assert "₹1,180.00" in captured_html[-1]


async def test_qr_amount_deducts_expected_tds_on_invoice_and_statement(
    async_client: httpx.AsyncClient, db_session, crm: FakeCrm, monkeypatch
):
    """P7R.6: reuse collection_service.amount_to_chase so QRs ask for balance net of expected TDS."""
    inv_htmls: list[str] = []
    stmt_htmls: list[str] = []
    real_inv = pdf_render.invoice_html
    real_stmt = pdf_render.statement_html

    monkeypatch.setattr(pdf_render, "invoice_html", lambda *a, **kw: (inv_htmls.append(real_inv(*a, **kw)) or inv_htmls[-1]))
    monkeypatch.setattr(pdf_render, "statement_html", lambda *a, **kw: (stmt_htmls.append(real_stmt(*a, **kw)) or stmt_htmls[-1]))

    assert (await _set_upi(async_client, "fillip@okicici", "Fillip Tech")).status_code == 200
    cust_id = customer(crm, name="TDS Co")
    issued = await issue(async_client, await draft(async_client, cust_id))

    # Set ₹100.00 expected TDS on the ₹1,180.00 issued invoice.
    row = await db_session.get(Invoice, uuid.UUID(issued["id"]))
    row.expected_withholding = Decimal("100.00")
    await db_session.commit()

    # Invoice QR asks for ₹1,080.00 (net of expected TDS), not ₹1,180.00.
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")).status_code == 200
    assert '<div class="upi-amt">₹1,080.00</div>' in inv_htmls[-1]

    # Statement QR also asks for ₹1,080.00.
    assert (await async_client.get(f"{BASE}/customers/{cust_id}/statement.pdf")).status_code == 200
    assert '<div class="upi-amt">₹1,080.00</div>' in stmt_htmls[-1]

    # Adding an unapplied advance payment of ₹200.00 reduces statement QR to ₹880.00.
    adv = await async_client.post(
        f"{BASE}/payments",
        headers=key(),
        json={
            "client_id": cust_id,
            "received_on": "2026-12-22",
            "amount": {"amount": 200.0, "currency": "INR"},
            "method": "bank_transfer",
        },
    )
    assert adv.status_code == 201, adv.text
    assert (await async_client.get(f"{BASE}/customers/{cust_id}/statement.pdf")).status_code == 200
    assert '<div class="upi-amt">₹880.00</div>' in stmt_htmls[-1]

    # With collections_on_net=False, invoice QR asks for full balance due (₹1,180.00).
    cur = await async_client.get(f"{BASE}/billing-settings")
    assert (
        await async_client.patch(
            f"{BASE}/billing-settings",
            headers={"If-Match": cur.headers["ETag"]},
            json={"collections_on_net": False},
        )
    ).status_code == 200
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")).status_code == 200
    assert '<div class="upi-amt">₹1,180.00</div>' in inv_htmls[-1]

    # Restore collections_on_net=True and pay ₹1,080.00 cash -> only ₹100 TDS remains, so QR is omitted.
    cur = await async_client.get(f"{BASE}/billing-settings")
    assert (
        await async_client.patch(
            f"{BASE}/billing-settings",
            headers={"If-Match": cur.headers["ETag"]},
            json={"collections_on_net": True},
        )
    ).status_code == 200
    await pay(async_client, cust_id, 1080.0, issued["id"])
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")).status_code == 200
    assert "data:image/svg+xml" not in inv_htmls[-1]
