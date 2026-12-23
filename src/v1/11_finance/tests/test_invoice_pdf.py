"""Tax invoice, credit note, and debit note PDFs (Money plan phase 7, step 7.2)."""
import uuid

import httpx
import pytest

from schemas.invoice import InvoiceResponse
from services import pdf_render
from tests.conftest import BASE, OTHER_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, key, pay

pytestmark = pytest.mark.asyncio

TINY_PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


async def test_tax_invoice_pdf_draft_issued_and_partial_payment(async_client: httpx.AsyncClient, crm: FakeCrm):
    crm.letterhead = {"header": {"uri": TINY_PNG, "ratio": 0.1}, "footer": {"uri": TINY_PNG, "ratio": 0.08}}
    cust_id = customer(crm, name="Apex Solutions")
    made = await draft(
        async_client,
        cust_id,
        price=5000.0,
        description="Cloud hosting",
        sac_code="998315",
        quantity=2,
        discount={"amount": 500.0, "currency": "INR"},
        gst_rate=18.0,
    )

    # Draft invoice PDF returns valid PDF and HTML carries DRAFT watermark + discount + SAC.
    draft_pdf = await async_client.get(f"{BASE}/invoices/{made['id']}/pdf")
    assert draft_pdf.status_code == 200, draft_pdf.text
    assert draft_pdf.headers["content-type"] == "application/pdf"
    assert draft_pdf.content.startswith(b"%PDF")
    assert 'filename="Tax invoice draft.pdf"' in draft_pdf.headers["content-disposition"]

    draft_html = pdf_render.invoice_html(
        pdf_render.Party(name="Fillip Test Pvt Ltd", gstin="29AABCF9876L1Z5"),
        pdf_render.Party(name="Apex Solutions"),
        InvoiceResponse(**made),
        images=pdf_render.LetterheadImages.from_json(crm.letterhead),
    )
    assert "TAX INVOICE" in draft_html
    assert "DRAFT" in draft_html
    assert "HSN/SAC 998315" in draft_html
    assert "Discount" in draft_html
    assert "lh-header" in draft_html and "lh-footer" in draft_html
    assert "not a tax invoice" not in draft_html

    # Issue invoice -> PDF no longer has DRAFT watermark and uses sanitized invoice number filename.
    issued = await issue(async_client, made)
    issued_pdf = await async_client.get(f"{BASE}/invoices/{issued['id']}/pdf")
    assert issued_pdf.status_code == 200, issued_pdf.text
    assert issued_pdf.content.startswith(b"%PDF")
    expected_name = issued["invoice_no"].replace("/", "-")
    assert f'filename="Tax invoice {expected_name}.pdf"' in issued_pdf.headers["content-disposition"]

    # Partial payment -> HTML shows Amount settled and Balance due.
    await pay(async_client, cust_id, 4000.0, issued["id"])
    after_pay = InvoiceResponse(**(await async_client.get(f"{BASE}/invoices/{issued['id']}")).json())
    paid_html = pdf_render.invoice_html(None, pdf_render.Party(name="Fallback"), after_pay)
    assert "DRAFT" not in paid_html
    assert "Amount settled" in paid_html
    assert "Balance due" in paid_html
    assert "4,000.00" in paid_html
    # Uses frozen client snapshot instead of fallback name.
    assert "Fallback" not in paid_html
    assert "Apex" in paid_html


async def test_credit_and_debit_note_pdfs_reference_original_invoice(async_client: httpx.AsyncClient, crm: FakeCrm):
    cust_id = customer(crm, name="Note Corp")
    issued = await issue(async_client, await draft(async_client, cust_id))

    cn_res = await async_client.post(
        f"{BASE}/invoices/{issued['id']}/credit-notes",
        json={
            "reason": "price_correction",
            "lines": [{"description": "Fee adjustment", "quantity": 1, "unit_price": {"amount": 200.0, "currency": "INR"}, "gst_rate": 18.0}],
        },
        headers=key(),
    )
    assert cn_res.status_code == 201, cn_res.text
    cn = cn_res.json()
    cn_pdf = await async_client.get(f"{BASE}/invoices/{cn['id']}/pdf")
    assert cn_pdf.status_code == 200, cn_pdf.text
    assert cn_pdf.headers["content-type"] == "application/pdf"
    assert cn_pdf.content.startswith(b"%PDF")
    assert f'filename="Credit note {cn["invoice_no"].replace("/", "-")}.pdf"' in cn_pdf.headers["content-disposition"]

    cn_html = pdf_render.invoice_html(
        None,
        pdf_render.Party(name="Note Corp"),
        InvoiceResponse(**cn),
        original_invoice_no=issued["invoice_no"],
    )
    assert "CREDIT NOTE" in cn_html
    assert issued["invoice_no"] in cn_html
    assert "Price Correction" in cn_html
    assert "Balance due" not in cn_html

    dn_res = await async_client.post(
        f"{BASE}/invoices/{issued['id']}/debit-notes",
        json={
            "reason": "additional_charges",
            "lines": [{"description": "Extra hours", "quantity": 1, "unit_price": {"amount": 500.0, "currency": "INR"}, "gst_rate": 18.0}],
        },
        headers=key(),
    )
    assert dn_res.status_code == 201, dn_res.text
    dn = dn_res.json()
    dn_pdf = await async_client.get(f"{BASE}/invoices/{dn['id']}/pdf")
    assert dn_pdf.status_code == 200, dn_pdf.text
    assert dn_pdf.content.startswith(b"%PDF")
    assert f'filename="Debit note {dn["invoice_no"].replace("/", "-")}.pdf"' in dn_pdf.headers["content-disposition"]

    dn_html = pdf_render.invoice_html(
        None,
        pdf_render.Party(name="Note Corp"),
        InvoiceResponse(**dn),
        original_invoice_no=issued["invoice_no"],
    )
    assert "DEBIT NOTE" in dn_html
    assert issued["invoice_no"] in dn_html
    assert "Additional Charges" in dn_html
    assert "Balance due" in dn_html


async def test_other_org_cannot_fetch_invoice_pdf(async_client: httpx.AsyncClient, crm: FakeCrm):
    issued = await issue(async_client, await draft(async_client, customer(crm)))
    other = await async_client.get(
        f"{BASE}/invoices/{issued['id']}/pdf",
        headers={"X-Organization-Id": str(OTHER_ORG_ID)},
    )
    assert other.status_code == 404


async def test_safe_pdf_filename_strips_unsafe_characters():
    assert pdf_render.safe_pdf_filename("Tax invoice", 'INV/2026-27/000001\r\n"bad') == "Tax invoice INV-2026-27-000001bad.pdf"
    assert pdf_render.safe_pdf_filename("Tax invoice", None) == "Tax invoice draft.pdf"
