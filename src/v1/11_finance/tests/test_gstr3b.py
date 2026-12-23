"""
GSTR-3B and the GST set-off (Money phase 8, step 8.5). The file is checked against GSTN's schema
(v7.0, `fixtures/gstr3b_save_v7.0.schema.json`); the set-off order against Circular 98/17/2019-GST.
"""
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import uuid

import jsonschema
import pytest

from models.document_tax import DocumentTaxLine
from models.gst_setoff import GstSetoff
from models.invoice import Invoice
from services.gst_setoff import HEADS, allocate
from tests.conftest import TEST_ORG_ID, TEST_SUPPLIER_GSTIN, FakeCrm, valid_gstin
from tests.test_finance_flow import BASE, KARNATAKA_ADDRESS, TODAY, draft, issue, key
from tests.test_gstr1 import MUMBAI, _each_item

SCHEMA = json.loads((Path(__file__).parent / "fixtures" / "gstr3b_save_v7.0.schema.json").read_text(), parse_float=Decimal)
VALIDATOR = jsonschema.Draft7Validator(_each_item(SCHEMA))
LAST_MONTH_END = TODAY.replace(day=1) - timedelta(days=1)
PERIOD = LAST_MONTH_END.strftime("%Y-%m")
QUERY = {"gstin": TEST_SUPPLIER_GSTIN, "period": PERIOD}
FILING = f"{BASE}/tax-filing"


def _amounts(*values) -> dict:
    return dict(zip(HEADS, (Decimal(v) for v in values)))


def test_the_circulars_illustration():
    """Circular 98/17/2019 paragraph 5: integrated 1000 / 300 / 300 owed, credit 1300 / 200 / 200."""
    used, cash, left = allocate(_amounts(1000, 300, 300, 0), _amounts(1300, 200, 200, 0))
    assert not any(cash.values())
    assert sum(left.values()) == 100
    assert used[0] == {"from": "iamt", "to": "iamt", "amount": 1000}
    assert sum(u["amount"] for u in used if u["from"] == "iamt") == 1300


def test_central_and_state_credit_never_pay_each_other():
    used, cash, left = allocate(_amounts(0, 0, 500, 0), _amounts(0, 800, 100, 0))
    assert (cash["samt"], left["camt"]) == (400, 800)
    assert used == [{"from": "samt", "to": "samt", "amount": 100}]

    used, cash, _left = allocate(_amounts(500, 0, 0, 0), _amounts(0, 300, 300, 0))
    assert [(u["from"], u["amount"]) for u in used] == [("camt", 300), ("samt", 200)] and cash["iamt"] == 0


async def _month_of_trade(client, crm: FakeCrm) -> None:
    near = crm.add_customer("Near", address=KARNATAKA_ADDRESS, gstin=valid_gstin("29"))
    far = crm.add_customer("Far", address=MUMBAI)
    await issue(client, await draft(client, near, price=10000), LAST_MONTH_END)  # CGST 900 + SGST 900
    await issue(client, await draft(client, far, price=1000), LAST_MONTH_END)  # IGST 180

    vendor = (await client.post(f"{BASE}/vendors", json={"name": "Supplier", "gstin": valid_gstin("27"), "state_code": "27"})).json()

    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    expense = next(a["id"] for a in accounts if a["code"] == "5900")

    async def bill(number: str, price: str, place: str, **line) -> None:
        res = await client.post(f"{BASE}/bills", json={
            "vendor_id": vendor["id"], "bill_date": LAST_MONTH_END.isoformat(), "due_date": TODAY.isoformat(),
            "place_of_supply": place, "vendor_invoice_no": number,
            "lines": [{"description": "Purchase", "unit_price": price, "tax_category_code": "SVC_18",
                       "ledger_account_id": expense, **line}],
        })
        assert res.status_code == 201, res.text
        assert res.json()["status"] == "open", res.text

    await bill("V-1", "5000", "29")  # IGST 900 claimable
    await bill("V-2", "1000", "29", itc_claimable=False)  # IGST 180 blocked


@pytest.mark.asyncio
async def test_the_months_figures_and_file(async_client, crm: FakeCrm):
    await _month_of_trade(async_client, crm)

    res = await async_client.get(f"{FILING}/gstr3b.json", params=QUERY)
    assert res.status_code == 200, res.text
    VALIDATOR.validate(json.loads(res.content, parse_float=Decimal))
    body = res.json()
    assert body["sup_details"]["osup_det"] == {"txval": 11000, "iamt": 180, "camt": 900, "samt": 900, "csamt": 0}
    assert body["inter_sup"]["unreg_details"] == [{"pos": "27", "txval": 1000, "iamt": 180}]
    available = {row["ty"]: row["iamt"] for row in body["itc_elg"]["itc_avl"]}
    assert available["OTH"] == 1080 and body["itc_elg"]["itc_rev"][0]["iamt"] == 180
    assert body["itc_elg"]["itc_net"]["iamt"] == 900

    summary = (await async_client.get(f"{FILING}/gstr3b", params=QUERY)).json()
    rows = {row["key"]: row for row in summary["rows"]}
    assert rows["itc_net"]["igst"] == "900.00" and rows["osup_det"]["cgst"] == "900.00" and summary["setoff"] is None


async def _balances(client) -> dict:
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    return {a["code"]: Decimal(a["balance"]["amount"] if isinstance(a["balance"], dict) else a["balance"]) for a in accounts}


@pytest.mark.asyncio
async def test_set_off_posts_once_and_the_payment_clears_it(async_client, crm: FakeCrm):
    await _month_of_trade(async_client, crm)

    res = await async_client.post(f"{FILING}/gst-setoff", json=QUERY)
    assert res.status_code == 201, res.text
    setoff = res.json()
    # IGST credit 900: 180 to IGST, the other 720 to CGST (any proportion), so CGST 180 and SGST 900 in cash.
    assert setoff["cash"] == {"igst": "0.00", "cgst": "180.00", "sgst": "900.00", "cess": "0.00"}
    assert setoff["cash_payable"] == "1080.00"
    after = await _balances(async_client)
    assert [after[code] for code in ("2100", "2101", "2102", "1202")] == [0, 0, 0, 0]
    assert abs(after["2108"]) == 1080

    again = await async_client.post(f"{FILING}/gst-setoff", json=QUERY)
    assert again.status_code == 200 and again.json()["id"] == setoff["id"]
    assert await _balances(async_client) == after
    assert (await async_client.get(f"{FILING}/gstr3b", params=QUERY)).json()["setoff"]["id"] == setoff["id"]

    paid = await async_client.post(f"{BASE}/statutory-payments", json={
        "kind": "gst", "period_month": PERIOD, "payment_date": TODAY.isoformat(), "amount": "1080", "challan_no": "CPIN1",
    })
    assert paid.status_code == 201, paid.text
    assert (await _balances(async_client))["2108"] == 0

    assert (await async_client.delete(f"{FILING}/gst-setoff/{setoff['id']}")).status_code == 204
    assert abs((await _balances(async_client))["2102"]) == 180


@pytest.mark.asyncio
async def test_unused_credit_carries_to_the_next_month(async_client, crm: FakeCrm):
    earlier = LAST_MONTH_END.replace(day=1) - timedelta(days=1)
    first = {"gstin": TEST_SUPPLIER_GSTIN, "period": earlier.strftime("%Y-%m")}
    res = await async_client.post(f"{FILING}/gst-setoff", json={**first, "opening_credit": {"cgst": "500"}})
    assert res.status_code == 201, res.text

    second = await async_client.post(f"{FILING}/gst-setoff", json=QUERY)
    assert second.json()["opening_credit"]["cgst"] == "500.00"

    refused = await async_client.delete(f"{FILING}/gst-setoff/{res.json()['id']}")
    assert refused.json()["detail"]["code"] == "SETOFF_NOT_LATEST"


@pytest.mark.asyncio
async def test_what_cannot_be_set_off(async_client, crm: FakeCrm):
    current = await async_client.post(f"{FILING}/gst-setoff", json={**QUERY, "period": TODAY.strftime("%Y-%m")})
    assert current.status_code == 422, current.text

    assert (await async_client.post(f"{FILING}/gst-setoff", json=QUERY)).status_code == 201
    earlier = (LAST_MONTH_END.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    late = await async_client.post(f"{FILING}/gst-setoff", json={**QUERY, "period": earlier})
    assert late.json()["detail"]["code"] == "SETOFF_OUT_OF_ORDER"


@pytest.mark.asyncio
async def test_a_custom_tax_component_is_left_out_with_a_warning(async_client, crm: FakeCrm, db_session):
    near = crm.add_customer("Near", address=KARNATAKA_ADDRESS)
    invoice = await issue(async_client, await draft(async_client, near, price=1000), LAST_MONTH_END)
    db_session.add(DocumentTaxLine(
        organization_id=TEST_ORG_ID, document_type="invoice", document_id=uuid.UUID(invoice["id"]), line_no=1,
        component_code="TOURISM", label="Tourism levy", behaviour="added", rate_percent=Decimal(2),
        base_amount=Decimal(1000), tax_amount=Decimal(20), rule_code="CUSTOM", return_box="tourism",
    ))
    await db_session.commit()

    for path in ("gstr1", "gstr3b"):
        res = await async_client.get(f"{FILING}/{path}", params=QUERY)
        assert res.status_code == 200, res.text
        assert any("TOURISM" in warning for warning in res.json()["warnings"])


@pytest.mark.asyncio
async def test_cess_credit_is_refused(async_client):
    res = await async_client.post(f"{FILING}/gst-setoff", json={**QUERY, "opening_credit": {"cess": "10"}})
    assert res.status_code == 422, res.text
    assert res.json()["detail"]["details"][0]["issue"] == "cess credit is not tracked yet"


@pytest.mark.asyncio
async def test_a_negative_month_is_warned_and_kept(async_client, crm: FakeCrm, db_session):
    near = crm.add_customer("Near", address=KARNATAKA_ADDRESS)
    earlier = LAST_MONTH_END.replace(day=1) - timedelta(days=1)
    invoice = await issue(async_client, await draft(async_client, near, price=1000), earlier)
    note = await async_client.post(f"{BASE}/invoices/{invoice['id']}/credit-notes", json={"reason": "other"}, headers=key())
    assert note.status_code == 201, note.text
    # Notes are dated today; move this one into the month being set off.
    row = await db_session.get(Invoice, uuid.UUID(note.json()["id"]))
    row.issue_date = LAST_MONTH_END
    await db_session.commit()

    res = await async_client.post(f"{FILING}/gst-setoff", json=QUERY)

    assert res.status_code == 201, res.text
    assert res.json()["cash_payable"] == "0.00" and res.json()["liability"]["cgst"] == "-90.00"
    assert [w.split()[0] for w in res.json()["warnings"]] == ["CGST", "SGST"]
    stored = await db_session.get(GstSetoff, uuid.UUID(res.json()["id"]))
    assert stored.detail["negative_liability"] == {"camt": "-90.00", "samt": "-90.00"}
