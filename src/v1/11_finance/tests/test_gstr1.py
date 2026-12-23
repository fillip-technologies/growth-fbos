"""
GSTR-1 (Money phase 8, step 8.4): issued invoices and notes land in the right table, and the file
passes GSTN's own JSON schema (v4.1, `fixtures/gstr1_save_v4.1.schema.json`).
"""
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path

import jsonschema
from openpyxl import load_workbook
import pytest

from tests.conftest import TEST_SUPPLIER_GSTIN, FakeCrm, valid_gstin
from tests.test_finance_flow import BASE, KARNATAKA_ADDRESS, TODAY, draft, issue, key

SCHEMA = json.loads((Path(__file__).parent / "fixtures" / "gstr1_save_v4.1.schema.json").read_text(), parse_float=Decimal)


def _each_item(node):
    """The published schema writes `items` as a one-element list, which validators read as "the first
    element only" (or reject under 2020-12). Make it apply to every element, as GSTN means it."""
    if isinstance(node, dict):
        return {k: _each_item(v[0] if k == "items" and isinstance(v, list) and len(v) == 1 else v) for k, v in node.items()}
    return [_each_item(v) for v in node] if isinstance(node, list) else node


VALIDATOR = jsonschema.Draft7Validator(_each_item(SCHEMA))
PERIOD = TODAY.strftime("%Y-%m")
QUERY = {"gstin": TEST_SUPPLIER_GSTIN, "period": PERIOD}
MUMBAI = {**KARNATAKA_ADDRESS, "city": "Mumbai", "state": "Maharashtra", "state_code": "27"}
ABROAD = {"line1": "1 Market St", "city": "San Francisco", "state": "CA", "state_code": "CA", "postal_code": "94105", "country": "US"}


def _crm_customer(crm: FakeCrm, address: dict, gstin: str | None = None) -> str:
    return crm.add_customer("Buyer", address=address, **({"gstin": gstin} if gstin else {}))


async def _sell(client, customer_id: str, price: float, **line) -> dict:
    return await issue(client, await draft(client, customer_id, price=price, **line))


async def _note(client, invoice: dict, kind: str, price: float) -> dict:
    res = await client.post(
        f"{BASE}/invoices/{invoice['id']}/{kind}-notes",
        json={"reason": "price_correction", "lines": [{"description": "Fix", "unit_price": {"amount": price, "currency": "INR"}}]},
        headers=key(),
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _file(client) -> dict:
    res = await client.get(f"{BASE}/tax-filing/gstr1.json", params=QUERY)
    assert res.status_code == 200, res.text
    assert "attachment" in res.headers["content-disposition"]
    VALIDATOR.validate(json.loads(res.content, parse_float=Decimal))
    return res.json()


@pytest.mark.asyncio
async def test_each_sale_lands_in_its_table(async_client, crm: FakeCrm):
    near_gstin, far_gstin = valid_gstin("29"), valid_gstin("27")
    near = await _sell(async_client, _crm_customer(crm, KARNATAKA_ADDRESS, near_gstin), 1000)
    far = await _sell(async_client, _crm_customer(crm, MUMBAI, far_gstin), 2000)
    large = await _sell(async_client, _crm_customer(crm, MUMBAI), 200000)
    await _sell(async_client, _crm_customer(crm, MUMBAI), 500)
    walk_in = _crm_customer(crm, KARNATAKA_ADDRESS)
    small = await _sell(async_client, walk_in, 3000)
    await _sell(async_client, _crm_customer(crm, ABROAD), 4000)
    await _sell(async_client, walk_in, 700, tax_category_code="EXEMPT")
    await _note(async_client, near, "credit", 100)
    await _note(async_client, far, "debit", 50)
    await _note(async_client, large, "credit", 1000)
    await _note(async_client, small, "credit", 1000)
    await draft(async_client, walk_in, price=99999)  # a draft is not a supply

    file = await _file(async_client)

    assert (file["gstin"], file["fp"]) == (TEST_SUPPLIER_GSTIN, TODAY.strftime("%m%Y"))
    b2b = {group["ctin"]: group["inv"] for group in file["b2b"]}
    assert b2b[near_gstin][0]["pos"] == "29" and b2b[near_gstin][0]["val"] == 1180
    assert b2b[near_gstin][0]["itms"][0]["itm_det"] == {"rt": 18, "txval": 1000, "camt": 90, "samt": 90, "csamt": 0}
    assert b2b[far_gstin][0]["itms"][0]["itm_det"] == {"rt": 18, "txval": 2000, "iamt": 360, "csamt": 0}
    assert [(g["pos"], g["inv"][0]["val"]) for g in file["b2cl"]] == [("27", 236000)]
    # small sales, with the credit note against the small one netted off
    others = {(row["sply_ty"], row["pos"]): row for row in file["b2cs"]}
    assert others[("INTRA", "29")]["txval"] == 2000 and others[("INTRA", "29")]["camt"] == 180
    assert others[("INTER", "27")]["txval"] == 500 and others[("INTER", "27")]["iamt"] == 90
    notes = {group["ctin"]: group["nt"][0] for group in file["cdnr"]}
    assert (notes[near_gstin]["ntty"], notes[near_gstin]["val"]) == ("C", 118)
    assert (notes[far_gstin]["ntty"], notes[far_gstin]["val"]) == ("D", 59)
    assert [(n["typ"], n["ntty"], n["pos"], n["val"]) for n in file["cdnur"]] == [("B2CL", "C", "27", 1180)]
    assert file["exp"][0]["exp_typ"] == "WPAY"  # no letter of undertaking on file
    assert file["exp"][0]["inv"][0]["itms"] == [{"rt": 18, "txval": 4000, "iamt": 720, "csamt": 0}]
    assert file["nil"]["inv"] == [{"sply_ty": "INTRAB2C", "nil_amt": 0, "expt_amt": 700, "ngsup_amt": 0}]

    hsn_b2b = {row["rt"]: row for row in file["hsn"]["hsn_b2b"]}
    assert hsn_b2b[18]["txval"] == 1000 + 2000 - 100 + 50 and hsn_b2b[18]["uqc"] == "NA"
    natures = {nature["doc_num"]: nature["docs"] for nature in file["doc_issue"]["doc_det"]}
    assert [(row["totnum"], row["net_issue"]) for row in natures[1]] == [(7, 7)]
    assert natures[4][0]["totnum"] == 1 and natures[5][0]["totnum"] == 3

    summary = (await async_client.get(f"{BASE}/tax-filing/gstr1", params=QUERY)).json()
    sections = {section["key"]: section for section in summary["sections"]}
    assert sections["b2b"]["count"] == 2 and Decimal(sections["b2b"]["taxable_value"]) == 3000
    assert sections["doc_issue"]["count"] == 11
    [warning] = summary["warnings"]  # the exempt sale's category names no SAC
    assert "no valid HSN/SAC code" in warning

    book = load_workbook(BytesIO((await async_client.get(f"{BASE}/tax-filing/gstr1.xlsx", params=QUERY)).content))
    assert book.sheetnames[:2] == ["b2b", "b2cl"] and book["b2b"].max_row == 3


@pytest.mark.asyncio
async def test_an_export_under_lut_is_without_payment(async_client, crm: FakeCrm):
    [registration] = (await async_client.get(f"{BASE}/tax-registrations")).json()
    res = await async_client.patch(
        f"{BASE}/tax-registrations/{registration['id']}",
        json={"lut_number": "AD290326000001", "lut_valid_from": f"{TODAY.year - 1}-04-01", "lut_valid_to": f"{TODAY.year + 1}-03-31"},
        headers={"If-Match": f'"{registration["version"]}"'},
    )
    assert res.status_code == 200, res.text
    await _sell(async_client, _crm_customer(crm, ABROAD), 2000)

    file = await _file(async_client)

    assert file["exp"][0]["exp_typ"] == "WOPAY"
    assert file["exp"][0]["inv"][0]["itms"] == [{"rt": 0, "txval": 2000, "iamt": 0, "csamt": 0}]


def test_the_schema_check_reaches_every_row():
    row = {"sply_ty": "INTRA", "typ": "OE", "pos": "29", "rt": Decimal(18), "txval": Decimal(1)}
    bad = {"gstin": TEST_SUPPLIER_GSTIN, "fp": "042026", "b2cs": [row, {**row, "pos": "Karnataka"}]}
    assert not VALIDATOR.is_valid(bad)


@pytest.mark.asyncio
async def test_an_empty_month_and_bad_requests(async_client):
    assert await _file(async_client) == {"gstin": TEST_SUPPLIER_GSTIN, "fp": TODAY.strftime("%m%Y")}

    for params, code in (
        ({"gstin": valid_gstin("27"), "period": PERIOD}, "GSTIN_NOT_REGISTERED"),
        ({"gstin": TEST_SUPPLIER_GSTIN, "period": "2026-13"}, "INVALID_RETURN_PERIOD"),
        ({"gstin": TEST_SUPPLIER_GSTIN, "period": "2024-12"}, "RETURN_PERIOD_TOO_OLD"),
    ):
        res = await async_client.get(f"{BASE}/tax-filing/gstr1", params=params)
        assert res.status_code == 422 and res.json()["detail"]["code"] == code, res.text
