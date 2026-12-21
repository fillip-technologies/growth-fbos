"""
Proforma invoices: their own number series, sent, cancelled and converted (once) into a tax
invoice, a PDF titled "Proforma invoice", and kept out of GST, receivables, revenue and payments.
"""
from datetime import date

import httpx
import pytest

from schemas.invoice import InvoiceResponse
from services import pdf_render
from tests.conftest import FakeCrm
from tests.test_finance_flow import BASE, TODAY, amount, customer, draft, issue, key, pay

pytestmark = pytest.mark.asyncio

LINE = {"description": "Annual licence", "unit_price": {"amount": 10000.0, "currency": "INR"}}


async def proforma(client: httpx.AsyncClient, customer_id: str) -> dict:
    res = await client.post(f"{BASE}/invoices", json={"doc_type": "proforma", "client_id": customer_id, "lines": [LINE]})
    assert res.status_code == 201, res.text
    return res.json()


def version(record: dict) -> dict:
    return {"If-Match": f'"{record["version"]}"'}


async def act(client: httpx.AsyncClient, record: dict, action: str, **headers) -> httpx.Response:
    return await client.post(f"{BASE}/invoices/{record['id']}/{action}", headers={**version(record), **headers})


async def test_proformas_number_in_their_own_series(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer_id = customer(crm)
    first, second = await proforma(async_client, customer_id), await proforma(async_client, customer_id)

    year = date.today().year
    assert (first["invoice_no"], second["invoice_no"]) == (f"PF-{year}-0001", f"PF-{year}-0002")
    assert (first["doc_type"], first["status"], amount(first["balance_due"])) == ("proforma", "draft", "0.00")
    assert amount(first["totals"]["grand_total"]) == "11800.00"  # its tax is shown

    # The tax invoices' series is untouched.
    invoice = await issue(async_client, await draft(async_client, customer_id))
    assert invoice["invoice_no"].endswith("000001")


async def test_sent_then_converted_once_into_a_linked_tax_invoice(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer_id = customer(crm)
    made = await proforma(async_client, customer_id)

    sent = (await act(async_client, made, "send")).json()
    assert sent["status"] == "sent" and sent["sent_at"] is not None
    assert (await act(async_client, sent, "send")).status_code == 409
    refused = await act(async_client, sent, "issue", **key())
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "PROFORMA_NOT_ISSUABLE"

    converted = await act(async_client, sent, "convert", **key())
    assert converted.status_code == 201, converted.text
    invoice = converted.json()
    assert (invoice["doc_type"], invoice["status"], invoice["converted_from_id"]) == ("tax_invoice", "draft", made["id"])
    assert [line["description"] for line in invoice["lines"]] == ["Annual licence"]
    assert amount(invoice["totals"]["grand_total"]) == "11800.00"
    assert converted.headers["Location"].endswith(invoice["id"])

    after = (await async_client.get(f"{BASE}/invoices/{made['id']}")).json()
    assert (after["status"], after["converted_to_id"]) == ("converted", invoice["id"])
    again = await act(async_client, after, "convert", **key())
    assert again.status_code == 409 and again.json()["detail"]["code"] == "PROFORMA_ALREADY_CONVERTED"
    assert again.json()["detail"]["meta"]["converted_to_id"] == invoice["id"]

    issued = await issue(async_client, invoice)
    assert issued["status"] == "issued" and issued["invoice_no"].endswith("000001")


async def test_a_cancelled_proforma_is_not_converted(async_client: httpx.AsyncClient, crm: FakeCrm):
    made = await proforma(async_client, customer(crm))
    cancelled = (await act(async_client, made, "cancel")).json()
    assert cancelled["status"] == "cancelled"
    refused = await act(async_client, cancelled, "convert", **key())
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "PROFORMA_NOT_CONVERTIBLE"
    assert (await act(async_client, cancelled, "cancel")).status_code == 409


async def test_send_cancel_and_convert_are_for_proformas_only(async_client: httpx.AsyncClient, crm: FakeCrm):
    invoice = await draft(async_client, customer(crm))
    for action, headers in (("send", {}), ("cancel", {}), ("convert", key())):
        res = await act(async_client, invoice, action, **headers)
        assert res.status_code == 409 and res.json()["detail"]["code"] == "NOT_A_PROFORMA", action


async def test_a_proforma_is_kept_out_of_money_and_tax_figures(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer_id = customer(crm)
    period = {"period": TODAY.strftime("%Y-%m")}
    gst_before = (await async_client.get(f"{BASE}/reports/gst-vs-cash", params=period)).json()
    summary_before = (await async_client.get(f"{BASE}/invoices/summary")).json()

    sent = (await act(async_client, await proforma(async_client, customer_id), "send")).json()

    assert (await async_client.get(f"{BASE}/reports/gst-vs-cash", params=period)).json() == gst_before
    summary = (await async_client.get(f"{BASE}/invoices/summary")).json()
    assert summary["by_status"] == summary_before["by_status"] and summary["outstanding"] == summary_before["outstanding"]
    refused = await pay(async_client, customer_id, 1000.0, sent["id"])
    assert refused.status_code in (409, 422), refused.text

    listed = (await async_client.get(f"{BASE}/invoices", params={"doc_type": "proforma"})).json()["data"]
    assert [row["id"] for row in listed] == [sent["id"]]


async def test_the_pdf_is_titled_proforma_invoice(async_client: httpx.AsyncClient, crm: FakeCrm):
    made = await proforma(async_client, customer(crm))
    res = await async_client.get(f"{BASE}/invoices/{made['id']}/pdf")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/pdf" and res.content.startswith(b"%PDF")
    assert f'filename="Proforma invoice {made["invoice_no"]}.pdf"' in res.headers["content-disposition"]


async def test_the_pdf_page_says_it_is_not_a_tax_invoice(async_client: httpx.AsyncClient, crm: FakeCrm):
    made = InvoiceResponse(**await proforma(async_client, customer(crm)))
    html = pdf_render.proforma_html(None, pdf_render.Party(name="Acme Pvt Ltd"), made, TODAY, draft=False)
    assert "<title>Proforma invoice PF-" in html and "PROFORMA INVOICE" in html
    assert "₹10,000.00" in html and "INR 10,000.00" not in html
    assert "not a tax invoice" in html and "DRAFT" not in html
