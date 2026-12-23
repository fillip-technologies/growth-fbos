"""The quarterly TDS worksheet (Money phase 8, step 8.6): Form 140 columns, challan links and checks."""
from datetime import date
from io import BytesIO

from openpyxl import load_workbook
import pytest

from services.tds_return import quarter_bounds
from tests.test_finance_flow import BASE

FILE = f"{BASE}/tax-filing/26q"


def test_quarters_of_a_financial_year():
    assert quarter_bounds("2026-27-Q1") == (date(2026, 4, 1), date(2026, 6, 30))
    assert quarter_bounds("2026-27-Q3") == (date(2026, 10, 1), date(2026, 12, 31))
    assert quarter_bounds("2025-26-Q4") == (date(2026, 1, 1), date(2026, 3, 31))


async def _bill(client, vendor_id: str, account: str, number: str, on: str, price: str) -> None:
    res = await client.post(f"{BASE}/bills", json={
        "vendor_id": vendor_id, "bill_date": on, "due_date": on, "vendor_invoice_no": number,
        "tds_enabled": True, "tds_section": "PROFESSIONAL_FEES",
        "lines": [{"description": "Advice", "unit_price": price, "ledger_account_id": account}],
    })
    assert res.status_code == 201 and res.json()["status"] == "open", res.text


async def _sheets(client, quarter: str) -> dict:
    res = await client.get(FILE, params={"quarter": quarter})
    assert res.status_code == 200, res.text
    book = load_workbook(BytesIO(res.content))

    def rows(name: str) -> list[dict]:
        values = list(book[name].iter_rows(values_only=True))
        return [dict(zip(values[0], row)) for row in values[1:]]

    return {"name": res.headers["content-disposition"], **{name: rows(name) for name in book.sheetnames}}


@pytest.mark.asyncio
async def test_form_140_links_challans_and_flags_what_is_missing(async_client):
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    account = next(a["id"] for a in accounts if a["code"] == "5900")
    ids = []
    for name, extra in (("With PAN", {"pan": "AABCV1234C", "deductee_type": "company"}), ("Without PAN", {"has_pan": False})):
        res = await async_client.post(f"{BASE}/vendors", json={"name": name, **extra})
        assert res.status_code == 201, res.text
        ids.append(res.json()["id"])
    await _bill(async_client, ids[0], account, "A-1", "2026-10-05", "100000")
    await _bill(async_client, ids[1], account, "B-1", "2026-11-05", "100000")
    paid = await async_client.post(f"{BASE}/statutory-payments", json={
        "kind": "tds", "tds_section": "194J", "period_month": "2026-10", "payment_date": "2026-11-07",
        "amount": "10000", "challan_no": "00012", "bsr_code": "0510001",
    })
    assert paid.status_code == 201, paid.text

    sheets = await _sheets(async_client, "2026-27-Q3")

    assert "Form140_2026-27-Q3.xlsx" in sheets["name"]
    first, second = sheets["Deductees"]
    assert (first["Deductee's PAN"], first["Section Code"], first["Challan reference Number"]) == ("AABCV1234C", "1027", 1)
    assert first["Total Tax Deducted"] == 10000 and first["Date of payment / Credited"] == "05/10/2026"
    assert first["To check"] in ("", None)
    assert second["Deductee's PAN"] == "PANNOTAVBL" and "no valid PAN" in second["To check"] and "no challan" in second["To check"]
    [challan] = sheets["Challans"]
    assert challan["Bank Challan No"] == "00012" and challan["Total Tax Deducted as per deductee annexure"] == 10000
    assert len(sheets["To check"]) == 1


@pytest.mark.asyncio
async def test_before_the_new_act_it_is_form_26q_and_a_bad_quarter_is_refused(async_client):
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    account = next(a["id"] for a in accounts if a["code"] == "5900")
    vendor = await async_client.post(f"{BASE}/vendors", json={"name": "Old", "pan": "AABCV1234C", "deductee_type": "company"})
    await _bill(async_client, vendor.json()["id"], account, "C-1", "2026-02-05", "100000")

    sheets = await _sheets(async_client, "2025-26-Q4")

    assert "Form26Q_2025-26-Q4.xlsx" in sheets["name"]
    [row] = sheets["Deductees"]
    assert (row["Section Code"], row["Deductee Code"], row["TDS - Income Tax"]) == ("4JB", "01", 10000)
    bad = await async_client.get(FILE, params={"quarter": "2026-28-Q1"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "INVALID_RETURN_PERIOD"
