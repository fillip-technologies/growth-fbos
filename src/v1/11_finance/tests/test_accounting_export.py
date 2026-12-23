"""
Exports of the books (Money phase 8, step 8.7): the Tally XML keeps the shape of Tally's own samples
(`fixtures/tally_*.xml`), and only what is in the books goes out.
"""
import csv
from decimal import Decimal
import io
from pathlib import Path
from xml.etree import ElementTree as ET
import zipfile

import pytest

import permissions
from services.accounting_export import _cell
from tests.test_journal_approval import require_approval
from tests.test_finance_flow import BASE, TODAY, customer, draft, issue, pay

FIXTURES = Path(__file__).parent / "fixtures"
RANGE = {"from": TODAY.isoformat(), "to": TODAY.isoformat()}


def _paths(element: ET.Element, prefix: str = "") -> set[str]:
    path = f"{prefix}/{element.tag}".replace("ALLLEDGERENTRIES", "LEDGERENTRIES")
    return {path}.union(*(_paths(child, path) for child in element)) if len(element) else {path}


def _sample(name: str) -> set[str]:
    return _paths(ET.fromstring((FIXTURES / name).read_bytes().replace(b"xmlns:UDF", b"UDF")))


async def _account(client, code: str) -> str:
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    return next(a["id"] for a in accounts if a["code"] == code)


async def _books(client, crm) -> None:
    buyer = customer(crm)
    invoice = await issue(client, await draft(client, buyer, price=1000))
    paid = await pay(client, buyer, 1180, invoice["id"])
    assert paid.status_code == 201, paid.text


@pytest.mark.asyncio
async def test_tally_zip_holds_ledgers_and_balanced_vouchers(async_client, crm):
    await _books(async_client, crm)

    res = await async_client.post(f"{BASE}/exports", json={"target": "tally", **RANGE})
    assert res.status_code == 200, res.text
    archive = zipfile.ZipFile(io.BytesIO(res.content))
    assert archive.namelist() == ["1-ledgers.xml", "2-vouchers.xml"]
    masters = archive.read("1-ledgers.xml")
    assert b'<TALLYMESSAGE xmlns:UDF="TallyUDF"><LEDGER Action="Create">' in masters
    ledgers = {
        ledger.findtext("NAME"): ledger.findtext("PARENT")
        for ledger in ET.fromstring(masters.replace(b"xmlns:UDF", b"UDF")).iter("LEDGER")
    }
    assert ledgers["Trade payables"] == "Sundry Creditors" and ledgers["GST output: CGST"] == "Duties & Taxes"
    assert ledgers["Income from services"] == "Sales Accounts"
    assert _paths(ET.fromstring(masters.replace(b"xmlns:UDF", b"UDF"))) <= _sample("tally_ledger_master.xml")

    vouchers = ET.fromstring(archive.read("2-vouchers.xml").replace(b"xmlns:UDF", b"UDF"))
    ours = {path for path in _paths(vouchers) if not path.endswith(("NARRATION", "UDF"))}
    assert ours <= _sample("tally_voucher.xml") | {"/ENVELOPE/BODY/DESC"}
    found = list(vouchers.iter("VOUCHER"))
    types = [v.findtext("VOUCHERTYPENAME") for v in found]
    assert "Sales" in types and "Receipt" in types
    for voucher in found:
        assert voucher.findtext("DATE") == TODAY.strftime("%Y%m%d")
        lines = voucher.findall("ALLLEDGERENTRIES.LIST")
        assert sum(Decimal(line.findtext("AMOUNT")) for line in lines) == 0
        for line in lines:  # debit: deemed positive, negative amount
            assert (line.findtext("ISDEEMEDPOSITIVE") == "Yes") == line.findtext("AMOUNT").startswith("-")


@pytest.mark.asyncio
async def test_zoho_csv_and_the_history(async_client, crm):
    await _books(async_client, crm)

    res = await async_client.post(f"{BASE}/exports", json={"target": "zoho", **RANGE})
    rows = list(csv.DictReader(io.StringIO(res.content.decode())))
    assert sum(Decimal(r["Debit"] or 0) for r in rows) == sum(Decimal(r["Credit"] or 0) for r in rows) > 0

    [run] = (await async_client.get(f"{BASE}/exports")).json()
    assert (run["target_system"], run["period_from"]) == ("zoho", TODAY.isoformat()) and run["entry_count"] >= 2

    bad = await async_client.post(f"{BASE}/exports", json={"target": "zoho", "from": RANGE["to"], "to": "2020-01-01"})
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_a_waiting_entry_is_not_exported(client_as):
    await require_approval(client_as)
    writer = client_as(permissions.JOURNAL_WRITE, permissions.LEDGER_READ)
    entry = await writer.post(f"{BASE}/journal-entries", json={
        "entry_date": TODAY.isoformat(), "memo": "Waiting",
        "lines": [
            {"account_id": await _account(writer, "5900"), "debit": "10"},
            {"account_id": await _account(writer, "3000"), "credit": "10"},
        ],
    })
    assert entry.json()["status"] == "pending", entry.text

    res = await writer.post(f"{BASE}/exports", json={"target": "zoho", **RANGE})

    assert res.content.decode().strip().count("\n") == 0  # only the header


def test_text_that_looks_like_a_formula_stays_text():
    assert (_cell("=1+1"), _cell("Rent")) == ("'=1+1", "Rent")
